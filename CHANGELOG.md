# 更新日志

## 未发布

- Yuki 自己出故障，不再连累已经派出去的活。此前她重启时丢了一次模型回答，任务失败，正在你电脑上跑的委派会一起被取消，之后只能开新会话，前面的上下文全丢了。现在只有明确取消或判定失败才会停掉它们；故障期间委派照常跑，结果留着，你说一句“继续”就接着用原来的会话。
- Yuki's own failure no longer takes down the work she handed out. When a restart lost a model answer, the task failed and the delegations still running on your computer were cancelled with it, so they had to start again in new sessions without their context. Now only a cancel or a deliberate "failed" stops them. Through a failure they keep running and their results are kept; say "continue" and she goes on in the same sessions.
- 任务醒来就知道自己派了哪些活。现场直接列出未结束和最近结束的子任务，带状态和可以直接再派的 Agent，不用先查一遍列表；被分享 Agent 的人看到的是自己能用的编号，此前卡片上是机主的编号，拿去派活会提示找不到。
- A task knows its subtasks when it wakes. The unfinished and the latest finished ones are listed with their state and the agent to delegate to, without a lookup first. A person whose agent was shared with them sees the ID they can use; the card used to show the owner's, which was refused.
- 只在最后给出回答的 Agent（如 agy），现在能查到它说过什么，此前总是空的；派活成功后，电脑还没回执时显示“已提交”，不再写成“未知”。
- What an agent that only answers at the end (such as agy) said can now be read; it used to come back empty. An accepted dispatch that the computer has not acknowledged yet is reported as submitted instead of unknown.
- 以 `**加粗**` 开头的消息不再被当成绑定在 `*` 上的插件命令，`*命令` 照旧。以上均无需迁移和改配置，不增加模型请求。
- A message that opens with `**bold**` is no longer taken for a plugin command bound to `*`; `*command` works as before. None of this needs a migration or configuration change or adds model requests.
- 问了谁，谁的回答就算数。此前 Yuki 替一个人办事、在群里 @ 另一个人问能不能做时，对方引用问题答了“同意”也叫不醒这项任务，只能等到定时器，每次白等几分钟；对方引用错了消息，想转交还会被拒绝。现在被 @ 到的人或私聊里被问的人一引用作答，任务马上继续，看得到原话和是谁说的；答得比登记等待还早也不会漏。没被问到的人替别人答不算。回答的那条消息照常有自己的回复，回答的人也不会因此能控制这项任务。
- Whoever Yuki asked can answer. When she worked for one person and asked somebody else in a group whether to go on, their quoted "yes" did not wake the task; it waited for its timer, minutes each time, and handing over an answer that quoted the wrong message was refused. Now a quoted answer from the person she mentioned, or asked in private, continues the task at once, with their words and their name, also when it came before the wait was registered. Nobody else can answer for them. The answering message still gets its own reply, and answering gives no control over the task.
- 私信跟着派活的平台走。在 QQ 上交代的事，此前写给某个人的私信会走对方的默认平台，可能发到两个月没用过的 Telegram。现在先用任务所在的平台，对方在那里没有账号才用默认平台。明确指定的入口和已暂停的私信不变。
- A private message leaves on the platform the task came from. A task given on QQ used to write to a person on their default platform, which could be a Telegram account they had not used for two months. The task's own platform now comes first, and the default is used when the person has no account there. A chosen entry and a paused route behave as before.
- 取消委派时如实说明还没确认停下。此前刚取消就显示“已取消”，但停止指令要过一两秒才到那台电脑，正在跑的脚本可能照样做完，Yuki 却已经告诉别人停了。现在取消的回执写明还没确认，并给出当时正在运行的步骤（ACP Agent），她会先查实际结果再说；电脑确认停下后，任务卡片才写“已结束”。
- Cancelling delegated work no longer claims that it has stopped. The record said "cancelled" at once, but the stop reaches that computer a second or two later and a running script may still finish, after Yuki had already told people it was off. The receipt now says that the stop is unconfirmed and names the step that was running (for ACP agents), so she checks what really happened first. The task's card says "ended" once the computer has confirmed it.
- 你把 Agent 分享给谁，谁就能像你一样用它，包括那台电脑上已登录的账号（比如 GitHub），Yuki 不再逐次回来问你。只想让人放取文件的，用单独的“电脑访问”授权。以上均无需迁移和改配置，不增加模型请求；提示和工具说明有小改动，升级后第一次请求会重建一次缓存。
- Whoever you share an agent with uses it as you do, including the accounts signed in on that computer, such as GitHub; Yuki no longer comes back to ask you each time. To let somebody only send and take files, use the separate computer access. None of this needs a migration or configuration change or adds model requests; a few words in the prompt and tool descriptions changed, so the first request after the upgrade rebuilds its cache once.
- 别人请你电脑上的 Agent 做的文件，现在可以取回来了。此前只能替对方把文件放进你的电脑，Codex 改好的图片却留在那里，对方拿不到。现在能往你电脑放文件的人，也能从同一个文件夹取：Agent 把成品存进 `Yuki-Received`，Yuki 就能替对方直接看、取回来或发到聊天里。不用再授权一次，以前给的授权自动包含。电脑上其他位置都读不到，指向外面的链接也不行；文件夹里的文件不论是谁放的都能取。需要连接器 0.10.13，旧连接器照常连接，只是取不了。无需迁移。
- Files that an agent on your computer made for someone else can now be taken back. Yuki could only place that person's files on your computer, so a picture Codex had finished stayed there. Whoever may send files to your computer can now also take files from the same folder: the agent saves its result in `Yuki-Received`, and Yuki can look at it, bring it back or send it to the chat. No second permission is needed, and permissions given earlier include it. Nothing elsewhere on the computer can be read, including through links that lead outside; every file in the folder can be taken, whoever put it there. It needs connector 0.10.13; older connectors keep working without it. No migration is needed.
- 委派给编码 Agent 的任务很大时，Yuki 不再因为内存不够而重启。有的 Agent 每改一次文件都会把整份文件的新旧内容报上来，几个大任务就有几百 MB。此前 Yuki 为了找出“还在等批准”的请求，每次都把这些内容全部读一遍，而桌面端会定时查，几次叠在一起就占满内存，正在进行的任务也会失败。现在只读请求本身和它的处理结果，内存占用与进度多少无关。无需迁移和改配置。
- Yuki no longer restarts for lack of memory when work handed to a coding agent grows large. Some agents report both full texts of a file with every edit, which adds up to hundreds of MB over a few big tasks. To find the requests still waiting for approval, Yuki read all of it every time; Desktop asks regularly, and overlapping reads used up the memory and made running tasks fail. It now reads only the requests and what became of them, so memory no longer depends on how much was reported. No migration or configuration change.
- 你可以让另一个人往你的电脑里放文件，这和“授权使用我的 Agent”是两回事，互不影响。Yuki 只能替对方把文件放进你主目录下的 `Yuki-Received`，不能替对方看别的文件，也不能运行任何东西；同名文件不会互相覆盖，已收到的不会自动删除。随时可以撤销，正在传的会停下；本机「完整访问」关掉时谁也放不进来。需要连接器 0.10.12，在桌面端更新即可，旧连接器照常连接。升级时自动建一张表（`0183`），个人 API 为 revision 20。
- You can let another person put files on your computer, separately from letting them use your agents; neither grant affects the other. On their behalf Yuki can only place files in `Yuki-Received` in your home folder. It cannot show them other files or run anything there, files of the same name never replace each other, and nothing is deleted for you. You can revoke it at any time, which also stops a file on its way, and nobody can send files while full access is switched off on that computer. It needs connector 0.10.12, updated from Desktop; older connectors keep working as before. The upgrade adds one table (`0183`) and the Client API is at revision 20.
- 直接让 Yuki 委派编码 Agent 时，不再先被拒一次。此前没有当前任务就不能委派，她得多花一到两次请求先登记任务；现在和用其他工具一样，第一次委派会自动登记。如果这里还有别的任务没结束，她仍然要先说明这次委派属于哪一个，不会挂错。委派说明里也写清了编码 Agent 读不到 Yuki 自己的文件夹，要先把文件复制到那台电脑。
- Asking Yuki to hand work to a coding agent no longer fails on the first try. A delegation used to need a registered task, which cost one or two extra requests; the first delegation now registers it, as other tools already do. If another task is still open here she must still say which one the delegation belongs to, so it cannot end up in the wrong one. The tool also explains that a coding agent cannot read Yuki's own folders, so files are copied to that computer first.
- 记录编码 Agent 的文件修改时，不再附带整份文件的前后全文。有的 Agent 每改一次都会把两份全文和改动本身一起报上来，两天就让数据库多了几百 MB，而这些全文没有地方会用到。现在保留改了哪个文件、改了什么和结果；如果某个 Agent 只报全文、没有另给改动内容，就仍然保留全文。已有记录不变，无需迁移。
- Yuki no longer stores the whole file before and after with every edit a coding agent makes. Some agents send both full texts next to the edit itself, which added hundreds of MB to the database in two days, and nothing uses them. The file, the change and its outcome are kept; when an agent sends only the full texts and no separate edit, they stay. Existing records are unchanged and no migration is needed.
- 后台任务不再因为 Yuki 自己打断请求而丢掉。插件送来的外部事件正在处理时，本人发来消息会先得到回复，但被打断的那次模型请求此前算作“结果丢失”，任务直接失败，外部事件没人处理；重启时正在进行的任务也一样。现在这类请求会从原处重新请求一次，目标、外部事件、查到的结果和已收到的补充都还在，最多多花一次请求。同一个任务恢复后不再被新消息反复打断，新消息最多等它一次请求。本人要求停止的任务不会回来；进程被强杀和服务商那边结果不明的请求仍然不重发。
- A background task is no longer lost because Yuki interrupted its own request. When someone wrote while an external event from a plugin was being handled, they were answered first, but the interrupted model request counted as a lost result: the task failed and nobody handled the event. A restart did the same to tasks in progress. Such a request is now sent once more from the same place, with the goal, the event, earlier findings and added instructions intact, at the cost of at most one extra request. Once resumed, the task is not interrupted again and a new message waits for at most one of its requests. A task the person stopped does not come back, and a killed process or an unknown outcome at the provider is still never repeated.
- 停止本人电脑上的命令时，如果电脑回答“没有这条命令”，就此结案。此前 Yuki 没有记下这个回答，会每秒重发一次取消，可以持续几个星期。早已取消、设备又无法处理的委派，在没有任何变化时也不再每两秒重查一遍。两处加起来占了空闲时大部分的数据库查询。以上均无需迁移和改配置，不改变提示和工具声明。
- Stopping a command on the person's own computer is now settled when the computer answers that it has no such command. Yuki did not record that answer and sent the same cancel every second, for weeks if need be. Delegations cancelled long ago that the device cannot act on are no longer worked out again every two seconds while nothing changes. Together these were most of the database queries of an idle installation. None of this needs a migration or configuration change, and prompts and tool declarations stay the same.
- 用别人授权给你的 Agent 做的任务，现在取消后那边真的会停。此前 Yuki 这边显示已取消，但发给对方电脑的停止指令没带上授权，每次都被自己拒绝，Agent 会继续做下去；这个失败还会反复触发看门狗报警，并让沙盒命令的结果晚到最多半分钟。对方电脑离线时解除任务、解除后自动拒绝遗留的请求，也一并修好；授权被撤销后同样能停。无需迁移和改配置。
- Cancelling a task you gave to an agent someone shared with you now stops it on their computer. Yuki showed it as cancelled, but the stop it sent did not name the grant, so Yuki refused its own command every time and the agent went on. The failure also kept raising watchdog alerts and delayed sandbox results by up to half a minute. Releasing such a task while the computer is offline, and denying what a released session still asks, are fixed as well, and all of it works after the grant was revoked. No migration or configuration change.
- ChatGPT 订阅的额度用完时会切到备用模型。OpenAI 有时在已经开始的回复流里报额度用完，并把它标成“无效请求”，此前 Yuki 当成请求写错而直接报错，配了备用模型也不回话。现在先认错误码；流里报“暂时查不到用量”时也会切换。已经有输出或用量的请求仍然不切换。额度恢复后，下一次对话自动用回订阅。无需迁移和改配置。
- Yuki goes on with the fallback model when the ChatGPT plan is used up. OpenAI sometimes reports this inside a stream that has already begun and labels it an invalid request; Yuki took that for a defect of its own and stayed silent although a fallback was set. The error code now comes first, and "usage unavailable" inside a stream switches as well. A request that already produced output or usage still does not switch. Once the plan is available again, the next conversation returns to it. No migration or configuration change.
- 手写过管理员权限表的部署可以直接升级：表里还写着已经删除的 `control.memory.rebuild` 时，Bot 照常启动，这一项不再有任何作用。新部署的向导和示例本来就没有写它。
- A deployment with a hand-written operator policy can upgrade as it is: when the policy still names the removed `control.memory.rebuild`, the Bot starts and the entry has no effect. The setup wizard and the example never wrote it.
- 任务意外停下时，发起它的人也会收到 Yuki 的私聊。此前只有超级管理员会知道，本人要等到自己来问。她只说哪件事停了、能不能接着做、在哪个聊天里说“继续”，不带编号、错误代码和别人的事；群里发起的任务要回原来的群里继续。同一次失败只说一次，几件一起停就合成一条；没有主动消息入口的人不发，Yuki 自己的、插件的和定时的任务也不发。升级前已经停下的不补发。每次通知通常多 2 次模型请求。
- When a task stops unexpectedly, the person who started it now hears it from Yuki in private. Until now only a superuser was told and the person had to ask. She says which thing stopped, whether it can go on and in which chat to say "continue", without IDs, error codes or anything about other people; a task from a group goes on in that group. One failure is told once and several together make one message. Nobody without a set private route is messaged, and Yuki's own, plugin and scheduled tasks are not announced to people. Tasks that stopped before the upgrade stay quiet. A notice usually costs 2 model requests.
- 说“继续”以后，任务真的会继续。Yuki 正在请求模型时进程被强行结束，任务会停下，因为不知道那次请求有没有结果；此前明确要求恢复时，她回答“已排队”，几秒后任务又以同样的原因停下。现在这个要求本身就是新指令，任务带着已有材料只发一次新请求，预算不重置，重复要求也不会多发；管理命令的恢复同样有效。没有人要求时仍然不会自动重发。
- Saying "continue" now really continues the task. When the process was killed during a model request, the task stopped because nobody could know whether that request had an answer; asked to resume it, Yuki said it was queued and seconds later it stopped again for the same reason. The request to resume is now a new instruction: the task goes on from what it already has with one new request, its budget is not reset, and asking twice does not send twice. Resuming from the operator command works the same way. Nothing is ever sent again without being asked.
- 编码 Agent 做到一半断线时，等它的任务不再一直等下去。用 ACP 接入的 Agent 出错、进程退出，或者连接器重启后，这一轮不会再有结果，但此前 Yuki 只看到“状态未知”，可能空等几个小时。现在她会被叫醒一次，看到“这一轮断了，结果未知，可以在原会话接着做”；结果未知不会写成失败，也不会自动重发。升级前就这样断开的，会在那台电脑下次连接时处理好。连接器不用更新，Claude 和 Codex 的处理不变。
- A task no longer waits forever for a coding agent whose turn broke. When an agent connected over ACP hit an error, exited, or its connector restarted, that turn could have no more result, but Yuki only saw "status unknown" and might wait for hours. She is now woken once and told that the turn broke, its result is unknown and it can go on in the same session; unknown is never recorded as failed and nothing is sent again on its own. Turns that broke this way before the upgrade are settled the next time that computer connects. The connector needs no update, and Claude and Codex behave as before.
- Dream 不会再因为一组出错而整个停住。模型偶尔会引用一条并不存在的记忆，此前这会让那一组永远停在“处理中”，当晚的运行结束不了，之后每晚也都不再开始，重启也会再错一次。现在只丢掉那一条结果，同组其他结果照常写入；其他意外错误也只影响自己那一组。
- One failing group no longer stops Dream. The model sometimes names a memory that does not exist; that left the group in progress for good, so the night never finished, no later night started, and a restart failed the same way. Now only that one result is dropped and the rest of the group is written, and any other unforeseen error ends with its own group.
- 长期记忆改由每晚的 Dream 从完整的经历里沉淀，不再每小时从聊天碎片里提取。此前提取时看不到已经记住了什么，记下的大多是原文里本来就有的短句。现在白天只写经历；晚上逐个会话把新经历读完，经历多的会话分几次读，对照已有记忆，只留下平时相处就该知道的东西（身份和关系、长期要求、稳定的喜好、长期计划、常用设备），拿不准就不写，情况变了就更新原来那条。写某个人的事必须有这个人自己说的话，私聊里得出的不会自动出现在群里。明确要求记住的、主人锁定的不会被改，每一条都能回滚。自省不再写事实和偏好。当场定下的长期规则、禁令和偏好会当作明确要求记住，不必说“记住”。没有 embedding 也完整可用。
- Dream 先处理最像的记忆。没有任何相似项的单条不再占名额、不再发请求，试过没有变化的一组排到后面；两条合并时保留更完整的那条，而不是固定保留更早的。
- 白天不再有每小时的提取请求：删除这一步（用途 `memory_extraction`），沉淀与整理共用每晚的上限，默认从 24 次提到 48 次；`.env` 里写着 `MEMORY_DREAM_MAX_MODEL_CALLS_PER_RUN=24` 或 `MEMORY_DREAM_MAX_CLUSTERS_PER_RUN=24` 的部署保持 24，建议改成 48 或删掉。旧模型配置里的 `memory_extraction` 读取时跳过，保存后移除。数据库升到 `0182`，删除提取任务表和从未用过的历史记忆重建（#798）及其命令；已有记忆和聊天记录不变。升级前写下的经历不补做，第一晚没有积压。
- Long-term memory now comes from the nightly Dream reading whole episodes, not from an hourly extraction of chat fragments. The extraction never saw what was already remembered, and most of what it kept was short sentences already in the chat history. During the day only episodes are written; at night Yuki reads the new ones conversation by conversation, a busy one in several requests, alongside the existing memories, and keeps only what someone close would simply know: identity and relationships, standing requests, stable preferences, long-term plans and everyday devices. When in doubt it writes nothing, and when something changed it updates the old entry. A person's fact needs that person's own words, and what a private chat yields never shows up in a group by itself. Entries someone asked to remember, or the owner locked, are left alone, and every change can be rolled back. Self-reflection no longer writes facts or preferences. A standing rule, ban or preference stated in the moment counts as a request to remember it, without the word “remember”. Everything works without embeddings.
- Dream looks at the most similar memories first. A fact nothing resembles no longer takes a slot or a request, and a group already tried without a change goes last. Merging two memories keeps the fuller one instead of always the earlier one.
- No more hourly requests during the day: the extraction (purpose `memory_extraction`) is gone, and distilling shares the nightly limit with consolidation. Its default rises from 24 to 48; an `.env` with `MEMORY_DREAM_MAX_MODEL_CALLS_PER_RUN=24` or `MEMORY_DREAM_MAX_CLUSTERS_PER_RUN=24` keeps 24, so change it to 48 or delete the line. An old `memory_extraction` route is skipped when read and removed on the next save. The database moves to `0182`, which drops the extraction job table and the never-used history rebuild (#798) with its commands; existing memories and chat history stay. Episodes from before the upgrade are not processed, so the first night has no backlog.
- 看图多的任务不再每看一张就重建一次缓存。此前一次请求最多带 16 张图，第 17 张起每来一张就去掉最旧的一张，前面缓存过的内容每次都要按全价重算；生产上三个各看了二十多张图的子任务，未命中的输入里大部分来自这里。现在超限时一次放掉较旧的一半，到下次用满之前请求只在末尾增长；刚取得、模型还没看过的图不会为此被放掉。默认上限从 16 提到 32，放掉一半后还剩约 16 张，和以前能带的差不多。直连 Claude 最多 20 张，因为它在超过 20 张时拒绝单边大于 3000 像素的图。已有部署的 `.env` 写着 `VISION_MAX_FRAMES_PER_TURN=16` 的保持 16，建议改成 32 或删掉这一行。提示和工具声明不变，不增加模型请求，无需迁移。
- A task that looks at many pictures no longer rebuilds its cache with every one. A request carried at most 16 images, and from the 17th on each new image removed the oldest one, so everything cached after it was billed in full again; in production this was most of the uncached input of three subtasks that viewed some two dozen images each. Exceeding the limit now removes the older half at once, and requests only grow at the end until it is full again. Images just obtained, which the model has not seen, are not removed for this. The default limit rises from 16 to 32, so the half that stays is about the 16 of before. A direct Claude connection carries at most 20, because above that Claude refuses any image with a side over 3,000 px. An existing `.env` with `VISION_MAX_FRAMES_PER_TURN=16` keeps 16; change it to 32 or delete the line. Prompts and tool declarations are unchanged, no model request is added and no migration is required.
- Yuki 用工具时的几个小坑：沙盒里 `/workspace` 变成真实目录，`find /workspace` 能列出文件，文件工具也接受 `/home/yuki/workspace/…`；`/tmp` 里的脚本和程序可以执行；本人电脑上的命令也能用 `on_finish` 的 `wait`、`keep`、`close`；被新消息打断的调用都说明“有新消息到了，这次没有执行”；读取已经结束的命令会说明已结束及原因，不再说“这次读取没有结果”。升级后 Manager 首次启动会自动拍一份整机快照并重建一次环境容器，工作区文件和已装软件保留，正在运行的命令会中断并记为 `environment_restored`，不重跑。无需迁移数据库。
- Several small problems when Yuki uses tools. In the sandbox, `/workspace` is now a real directory, so `find /workspace` lists files, and file tools also accept `/home/yuki/workspace/…`. Scripts and programs in `/tmp` can run. Commands on the person's own computer accept `on_finish` (`wait`, `keep`, `close`). Every call stopped by a new message now says that a new message came and the call did not run. Reading a command that is over says so and why, instead of "this read has no result". On its first start after the upgrade, Manager takes a snapshot of the computer and recreates the environment container once. Workspace files and installed software are kept; running commands are interrupted, recorded as `environment_restored` and not replayed. No database migration is required.

## 4.2.0

从 4.1.0 到本版的 [64 个 PR 与功能说明](docs/releases/v4.2.0.md) 涵盖一个模型 API 配全能力、原生看视频、ChatGPT 订阅、多任务与插话、按人授权 Agent、任务唤醒的缓存续接和夜间统一发布记忆。数据库升到 `0181`，设备协议仍为 5，升级前请阅读[升级指南](docs/upgrade-4.2.0.md)。

See the [4.2.0 release notes](docs/releases/v4.2.0.en.md) and [upgrade guide](docs/upgrade-4.2.0.en.md). The entries below record changes in development order, including steps that were later replaced.

### 开发记录

- 视频交给主模型自己看，声音也能听到。模型能收视频时，`view_file` 另发一次请求把整段视频交给它，返回带时间点的文字回答；此前一律截成最多 16 张画面，没有声音。支持 Gemini、千问（只看画面）、Kimi、MiniMax、豆包、智谱、OpenRouter，以及用 API Key 的 OpenAI GPT-6.3 Astra。小的 H.264 原样发送，其他编码或太大的先在本机压缩。模型不收、拒绝或没有回答时仍然截画面。新部署配置时用一段 3 秒视频确认并写入 `video_input`；已有部署给 Profile 的 `capabilities` 加上它才会生效，不加则没有变化。ChatGPT 订阅不收视频和音频。无需迁移。
- The main model now watches videos itself, sound included. When it takes video, `view_file` hands it the whole recording in a request of its own and returns an answer with timestamps; every video used to be cut into at most 16 silent stills. This covers Gemini, Qwen (picture only), Kimi, MiniMax, Doubao, Zhipu, OpenRouter and, with an API key, OpenAI's GPT-6.3 Astra. A small H.264 file goes out as it is; other codecs and larger files are compressed locally first. Stills remain for a model that takes no video, refuses it or gives no answer. Setup confirms the ability with a three-second clip and writes `video_input`; an existing deployment changes only after adding it to a Profile's `capabilities`. A ChatGPT plan takes neither video nor audio. No migration is required.
- 只填一个模型 API，新部署就是完整的 Yuki。配置时用几个极小的请求问清这个 API 会什么：能不能看图、接受多长的输出、同一把密钥有没有向量和语音转写，能用的直接接上；服务当时没有回应也不阻止部署。联网搜索沿用这把密钥，在同一主机另发一次请求，中转也默认打开，网页由 Yuki 自己读取；Groq、Mistral、硅基流动和 Together 没有带来源的搜索接口，只能读网页。主模型能看图时，表情识别和插件看图也一律由它完成，独立 Vision 只在主模型看不了图时使用（此前配了就优先用它）。默认输出上限从 8192 提到 32768，超时从 120 秒提到 600 秒，Dream 的输出上限从 4096 提到 16384，模型接受不了的自动用小的。修复三处连不上：Kimi、智谱和 MiniMax 因为没有推理档位，第一条消息就被 Yuki 自己拦下；OpenAI 与 Azure 预设改用 Responses，GPT-6 在 Chat Completions 上不接受同时使用工具和推理。语音转写新增 DeepSeek、MiniMax、xAI 和 Gemini 的接口。终端向导直接选服务商，和桌面端同一份列表。已经写明的搜索、语音和向量配置不变；没写搜索方式的旧连接升级后会得到上述搜索，直连 Claude 的由内联改为单独请求，提示缓存重建一次。无需迁移。
- One model API is now enough for a complete Yuki. Setup asks that API a few tiny questions: whether the model reads pictures, how long a reply it accepts, and whether the same key offers embeddings and speech recognition. What works is connected; an address that does not answer does not stop the installation. Web search uses the same key in a request of its own on the same host, is on behind relays too, and Yuki reads pages itself; Groq, Mistral, SiliconFlow and Together have no search that returns sources, so only page reading is available there. A main model that sees now also reads stickers and pictures from plugins; a separate Vision connection, which used to come first, only helps a main model that cannot. The default output limit rises from 8192 to 32768 tokens, the timeout from 120 to 600 seconds and Dream's output from 4096 to 16384, with smaller values where a model refuses them. Three connections that could not chat now can: Yuki itself stopped the first message to Kimi, Zhipu and MiniMax because they have no reasoning effort, and the OpenAI and Azure presets use Responses, because GPT-6 refuses tools together with reasoning on Chat Completions. Speech recognition gains the interfaces of DeepSeek, MiniMax, xAI and Gemini. The terminal wizard picks a service from the same list as Yuki Desktop. Search, speech and embedding settings already written down do not change; an older connection without a search choice gains the search above, and a direct Claude connection moves from inline search to a separate request, which rebuilds its prompt cache once. No migration.
- 没有 embedding 也能完整运行。此前 Dream 必须有向量才能开始，没配的部署从不收尾：明确要求记住的内容、人物画像和经历目录都不会自动带进对话，健康检查却显示正常。现在 Dream 照常合并、更新画像并发布，按文字给记忆分组；配了 embedding 的部署分组方式不变。定时整理错过了钟点（例如笔记本合着盖子）会在醒来后补上最近一次，每天仍至多一次。无需迁移。
- Yuki now runs in full without embeddings. Dream used to require vectors, so an installation without them never finished one: facts someone explicitly asked her to remember, person profiles and the episode list never entered the conversation on their own, while health reported no problem. Dream now merges, updates profiles and publishes as usual, grouping memories by their text; installations with embeddings group them as before. A scheduled run missed because the computer was asleep is made up when it wakes, the latest one only and still at most once a day. No migration.
- 新部署默认打开定时任务和 Yuki 自己的并行子任务。已有部署的 `.env` 写着 `false` 的保持不变，想要一致就把 `AUTOMATION_ENABLED` 和 `SUBAGENTS_ENABLED` 改成 `true`；没有写这两项的，升级后随默认值打开。
- New installations have scheduled tasks and Yuki's own parallel subtasks switched on. An existing `.env` that says `false` is left alone: set `AUTOMATION_ENABLED` and `SUBAGENTS_ENABLED` to `true` for the same behaviour. Without these entries, the new default applies after upgrading.
- 主对话可以用 ChatGPT 订阅代替 API Key（#493）。在 Yuki Desktop 的「设置 → 模型」登录并选好模型、备用和上限，或用 `yuki admin model oauth login` 登录后自己写 Profile 的 `oauth_account`。Yuki 自己登记、自己续期，不读取 Codex 的凭据；令牌只发给 OpenAI，不进 TOML、数据库和日志。订阅额度用完、登录失效时，新请求按已有的 `[fallbacks]` 切到备用模型；跑到一半用完的根 Work 重排一次，在备用模型上接着做，不重跑工具、不重置预算。可设每周用量上限（credits），到了就不再用订阅开新请求，已经开始的跑完。上限按 Yuki 自己的调用记录计算，不含同一账户在别处的用量。订阅路线按 OpenAI 的缓存规则排列本轮内容，下一轮能复用整段聊天。联网搜索默认由订阅另发一次请求，结果留在本轮历史，后面几步都看得到出处。OpenAI 原生搜索后，模型的私有引用标记不再出现在回复里。不配置就没有变化，无需迁移；回滚到旧代码前须先删掉 `[oauth_accounts]`、`oauth_account` 和 `credit_rates`。
- The main chat can run on a ChatGPT plan instead of an API key (#493). Sign in under Settings → Models in Yuki Desktop and choose the model, fallback and limit there, or run `yuki admin model oauth login` and name the `oauth_account` in a Profile yourself. Yuki registers and refreshes its own sign-in and never reads Codex credentials. Tokens go to OpenAI only, not to TOML, the database or logs. When the plan runs out or the sign-in expires, new requests move along the existing `[fallbacks]`; a root Work caught midway is requeued once and continues on the fallback without repeating tools or resetting its budget. An optional weekly limit in credits stops new requests on the plan while started ones finish. It is counted from Yuki's own call records and excludes the account's use elsewhere. Requests on the plan are ordered for OpenAI's cache rules, so the next turn reuses the whole chat. Web search on the plan runs in its own request by default, so its results stay in the turn and every later step still sees the sources. After an OpenAI hosted search the model's private citation marks no longer reach the reply. Nothing changes without this configuration and no migration is needed; remove `[oauth_accounts]`, `oauth_account` and `credit_rates` before rolling back to older code.
- 系统规则写明角色运行在开源项目 YuanYeYouTao/Yuki 上，问到自己是哪个项目时不再靠名字猜。仓库的默认人格 `config/SOUL.md` 换成新版，语气示例更多。它只用于新部署的初始化，已有的 `character/SOUL.md` 不变。升级后系统提示缓存重建一次，无需迁移。
- The system rules now state that the character runs on the open-source project YuanYeYouTao/Yuki, so she no longer guesses from her name when asked. The default persona in `config/SOUL.md` is replaced by a newer one with more tone samples. It only seeds new deployments; an existing `character/SOUL.md` is untouched. The system prompt cache is rebuilt once after upgrading, and no migration is needed.
- 删除「只 @ 了你，没有附带文字；请自然地回应这次招呼」这句提示。各平台的空 @ 已经和普通发言一样显示为发送者加 `@角色名`；这句话替对方断定是在打招呼，又看不出是谁发的，只剩平台不会送来的无正文事件还会用到。没有正文、附件和引用的事件现在一律不进入模型。无需迁移。
- Remove the prompt that told the model someone “only @ed you” and to answer the greeting. A bare @ from any platform already reads like an ordinary line: its sender and `@` with the character's name. The sentence decided for the person that this was a greeting and hid who it came from, and only an event without a body, which no platform delivers, still used it. An event with no text, attachment or quote now never reaches the model. No migration is required.
- 新的一轮和被唤醒的 Work 都能看到同一会话里正在办的其他工作（#930）。运行资料用「进行中的其他工作」取代 `available_work`，每个 Work 一行：完整编号、来源、状态或在等什么、在做什么、是否可续接。原来只列来源完全相同的 Work，而且有当前 Work 时不列，于是同一件事会被重复动手。私聊里显示该 Work 笔记的下一步，没有笔记时显示触发它的原消息；群聊只显示原消息，不显示别人的笔记，也不引用插件通知的原文。这只是事实，不拦截、不合并，续接和修改的权限不变。列表不进公共历史，不影响前面的缓存前缀，不增加模型请求；每次激活固定一次索引查询。无需迁移。
- A new round and a woken Work are both told which other Works are running in the same conversation (#930). In the runtime context, “进行中的其他工作” replaces `available_work` with one line per Work: full ID, source, state or what it waits for, what it is doing, and whether it can be resumed. Only Works of exactly the same source used to be listed, and none while a Work was current, so the same matter was taken up twice. A private chat shows the next step of a Work's note, or the message that opened it. A group shows only that message, never another member's note or the text of a plugin notice. It is a fact: nothing is blocked or merged, and the checks on resuming and editing are unchanged. The list stays out of the public history and after the cached prefix, adds no model request, and costs one indexed query per activation. No migration is required.
- 进度笔记不再因为一条依据对不上而整份丢掉（#931）。`refs` 按原样保存，只供模型自己回看；写 `goal` 时目标为空、写了没有的前缀或编号，都不影响保存。这项存在性核对原本服务于已删除的公共笔记（#316），现在没有读取方。只有 `artifact:` 仍按当前读取身份核对：有权读取且未过期的产物随笔记保留，其余不保留、不授权。笔记的人物、会话、代次和隐私代次规则不变，工具声明不变，无需迁移。
- A progress note is no longer dropped whole because one reference does not resolve (#931). `refs` are stored as written, for the model's own use; citing `goal` on a Work without one, an unknown prefix or a number that belongs to nothing no longer refuses the note. That existence check served the public notes removed in #316 and has no reader left. Only `artifact:` is still checked against the current reader: an unexpired artifact it may read is kept with the note, any other is neither kept nor made readable. The person, conversation, generation and privacy rules of notes, and the tool declarations, are unchanged. No migration is required.
- 谁续接编码 Agent 委派，委派就归谁；能续接它的工作也能等它（#844）。此前原来的工作还没结束时，续接出的结果一直归原来的工作，续接方等不了也收不到，只能反复定时查看。现在结果、提问和完成收拢都归续接方，原来的工作不再把它列为未结束子任务，已经登记的等待照常得到结束信号。还在运行的一轮不转移；别人的、其他会话的委派仍不能等。删去续接时对原工作状态与等待的检查，以及每次到期对归属的重复核对。`wait` 被拒时的说明随之更新，提示、工具声明和唤醒材料的装配不变，不增加模型请求，无需迁移。
- Whoever resumes a coding Agent delegation owns it, and a Work that may resume it may wait on it (#844). While the earlier Work was still open, the resumed round's result used to stay with that Work: the resumer could neither wait for it nor receive it and fell back to checking on a timer. The result, questions and completion now belong to the resumer, the earlier Work no longer lists the delegation as unfinished, and a wait it had registered still gets its ending. A round that is still running does not move, and delegations of other people or other conversations still cannot be waited on. The checks of the earlier Work's state and waits on resume, and the repeated ownership check on every tick, are gone. The refusal text of `wait` is updated; prompts, tool declarations and wake assembly are unchanged, no model request is added, and no migration is required.
- 父工作不会在没看过子任务结果时收尾（#924）。此前把活派出去、没登记等待就结束的一轮，会在结果到达后沿用先前的结束决定直接完成，模型没看过结果，也没人告诉用户。现在提交完成前若有子项交回而模型还没看过的结果，就撤回结束决定，带着结果再问一轮；看过后仍结束就照常完成。委派给本机 Agent 的和 Yuki 自己的子任务一样处理。已登记等待的、子项只是等待或暂停的、父项自己取消的、后台命令完成的都不多问；委派已由另一个工作续接时，结果归续接方。只有这种情况多一次模型请求。无需迁移。
- A parent Work no longer completes over a subtask result its model has not seen (#924). A round that handed work out and ended without registering a wait used to complete on its earlier decision once the result arrived: the model never saw it and nobody told the user. An unread result a child returned now withdraws that decision and is shown in one more round; ending again after reading it completes as usual. Delegations to local Agents and Yuki's own subtasks behave alike. Registered waits, children that only wait or pause, children the parent cancelled itself and finished background commands buy no extra request, and a delegation another Work resumed reports to that Work. Only this case costs one more model request. No migration is required.
- 一轮有对应的人就按这个人当前的权限执行，没有就只管 Yuki 自己的工作（#920）。私聊里的插件通知、SELF 唤醒和 SELF 自己定的日程此前没有任何人的权限，查任务、等待、记忆、设备、外部 Agent 和超级管理员插件工具都被拒绝；现在按私聊对方的权限执行，不使用授权通知的超级管理员的权限。群里的插件通知和 SELF 可以等待、查自己的任务、引用自己刚发出的消息，不使用任何人的设备和授权。续跑、重启和子任务沿用同一个人，并复核是否停用、账号是否转手、投递授权是否有效。SELF 的记忆、经历和日程仍归 SELF；对方在 SELF 回合进行时说的话开自己的一轮，要求记住或安排的事归对方。通知和本人日程提问后等待引用回复，现在能收到答复，此前会一直等下去。通知正文不能当作对方的话写入记忆，通知回合的 `send` 仍只发给原收件人。提示和工具声明不变，插件 SDK 不变，无需迁移，旧 Work 照常续跑。
- A round that corresponds to a person uses that person's current authority; a round that corresponds to nobody only manages Yuki's own work (#920). A private plugin notification, a private SELF wake and a schedule SELF made there had nobody's authority, so tasks, waits, memories, devices, external Agents and administrator plugin tools were refused; they now use the counterpart's authority, never that of the administrator who granted the notification. A group notification or group SELF wake may wait, read its own tasks and cite what it just sent, with nobody's devices or grants. Resumes, restarts and subtasks keep the same person and check again that they are enabled, still own the account and still have the delivery grant. SELF's memories, experiences and schedules stay SELF's, and what the counterpart says while SELF is busy opens a round of their own, so what they ask for is theirs. A notification or a person's schedule that asks something and waits now gets the quoted answer; it used to wait for ever. A notification's text is never stored as the counterpart's words, and `send` in a notification round still reaches only its granted recipient. Prompts, tool declarations and the plugin SDK are unchanged, no migration is required and older Works resume as before.
- 没有起名的工作在 App 列表、详情、`get_tasks` 和新一轮看到的在办工作里显示触发它的原消息（#922）。此前新一轮只知道有个工作在等，看不出在办什么，会把同一件事再做一遍。App 接口的 `goal` 此时返回这句原话并新增 `goal_source: request`，桌面端无需更新；群里查任务不会带出私聊原文。存储的目标仍为空，不改变收尾判断。无需迁移。
- A Work that never named a goal is shown by the message behind it, in the App list and detail, in `get_tasks` and in the open Works a new round is told about (#922). A new round used to learn only that some Work was waiting, and could do the same thing again. The App API returns those words as `goal` with a new `goal_source: request`, so the desktop client needs no update, and a group listing never quotes a private message. The stored goal stays empty and endings are unchanged. No migration is required.
- 插件通知唤醒 Yuki 时，事件时间按默认时区显示并带偏移；此前是不带时区的 UTC，会被当成本地时间转告用户。编码 Agent 运行时不接收追加的要求时，`message_task` 和 `start_subtask` 的拒绝都说明等这一轮结束后用 `manage_task resume` 在同一会话继续；此前两条拒绝互相指向对方，还列出此处用不上的原生动作。拒绝条件、工具声明和存储不变，无需迁移。
- A plugin notification that wakes Yuki now shows its event time in the default timezone with an offset; it used to be UTC without a zone, which was then repeated to the user as local time. When a coding Agent takes no further text while it runs, the refusals of `message_task` and `start_subtask` both say to continue the same session with `manage_task resume` after the round ends; they used to point at each other and to list native actions of no use there. What is refused, the tool declarations and storage are unchanged, and no migration is needed.
- 一条直接请求唤醒正在等消息的其他工作时，信号写明由哪个工作处理、当前状态和最近的回执（#922）。此前只提示“另行处理”，生产上出现过两个工作先后对同一环境执行安装、互相覆盖。还没登记工作时如实写明；原文不在当前聊天里才附上；群里不展示其他成员工作的回执。事实只写在本次唤醒末尾，不进入可复用材料，不增加模型请求。无需迁移。
- When a direct request wakes other Works that wait for a message, the signal now says which Work handles it, its current state and its latest receipts (#922). It used to say only "handled elsewhere", and in production two Works then installed over each other. A request without a registered Work is reported as such, its text is attached only when the current chat does not show it, and a group observer does not see another member's receipts. The facts live at the end of that one wake, outside reusable material, and add no model request. No migration is required.
- 看门狗不再报告「协议存储清理停滞」（`protocol_gc_stalled`）。子任务在根任务结束 7 天后归档，同时放开它的协议对象；检查只看对象的创建时间，刚放开、还没轮到下一次清理的对象就被当成 8 天没人清理。生产上 5 次报告都出现在归档后 1 到 5 分钟，对象随后照常回收。清理真的停下、存储涨到上限的八成时，仍由 `protocol_storage_near_cap` 报告。旧版留下的这类问题会自行关闭，无需迁移。
- The watchdog no longer reports `protocol_gc_stalled`. A subtask is archived 7 days after its root closes and releases its protocol objects at that moment; the check read only when an object was created, so objects released minutes ago, before the next cleanup pass, looked like 8 days of missed cleanup. All 5 production reports came 1 to 5 minutes after an archive, and the objects were reclaimed as usual. If cleanup really stops, `protocol_storage_near_cap` still reports it at 80% of the cap. Issues left open by the earlier version close by themselves. No migration.
- 工作中收到的本人插话，看过就归 Yuki 处理，后端只接手没看到的（#921）。此前每条没有登记归属的插话在她停下等待后都另建一个工作，13 天内 16 个这样的工作用了 152 次请求，多数只为确认事情已经办完。现在她自己结束的一轮把展示过的插话一并记为看过，不再需要用 `update(event_id/event_ids)` 采纳；没看到的插话把原工作唤醒一次；只有一轮中途坏掉或原工作已结束时才另建一次并带上原执行的回执。删除采纳参数、`adopted_work` 字段和只为采纳服务的分支。App 与 ACP 里没有得到单独答复的追问，会以当时的业务发送作为结果返回。无需迁移，旧记录照读。
- A follow-up that arrives while Yuki is working belongs to her once she has seen it; the backend only takes over what she never saw (#921). Every follow-up without a registered owner used to become its own Work as soon as she stopped to wait: 16 such Works bought 152 requests in 13 days, mostly to find out that nothing was left to do. A round she ends herself now settles everything it showed, with no adoption through `update(event_id/event_ids)`. An unseen follow-up wakes the original Work once. A new Work is created once only when a round broke or the original already ended, and it still gets the original receipts. The adoption parameters, the `adopted_work` field and the branches behind them are gone. In App and ACP, a follow-up without its own answer returns what was sent while it was shown. No migration is required and old records stay readable.
- 修复子任务启动成功后，桌面端仍将启动步骤显示为运行中的问题（#845）。Work 唤醒时会列出尚未结束的子任务 ID，回执移出窗口后仍可按需查询。保留外部委派的真实派发状态和历史回执，无需迁移或修改配置。
- 父任务读外部委派时能区分本轮结果、结果之后的活动和后台任务（#843）。时间线改为从新到旧（`order: newest_first`），首屏就是最新事实，`next_cursor` 是可原样回填的字符串，翻向更旧的一页，恰好满页的末页直接为 null。本轮结果只取记录当前修订已发布的结果，同一人从其他会话也能读到，续派或自启回合未结束、或父任务交还了运行中的一轮时没有；它由原生事件结算时，那条事件带 `result: true`（取消、续派被拒等不标记）。首屏不含这条事件时 `get_tasks(id=委派)` 另附本轮结果 `result`（同一张结果卡，不附检查点），含它或翻页时不附，结果正文不重复。目录的 `result_ref.revision` 是结果实际发布时的修订。终态记录的卡片增 `after_result`（父项拿到的那份结果之后的事件数），`status_line` 写“本轮已完成，之后收到 N 条进展”；被取消后又有原生自启回合、续派被取消而原生未回结果时也按这份结果计数。`background` 列出见过帧、未见结束回执的任务（不说明执行过）和已结束数，执行者从未公开这类事实时为 `"unknown"`，与空列表区分。唤醒父任务的结果卡在执行者随结果报告了未结束任务时带 `background_tasks`，没有时字节不变。连接器 0.10.6 的 Claude 驱动把 SDK 的 task 帧按任务开始时的回合上报为只含结构化字段（含 SDK 判定的 `ended`）的进度，结果附 `background_tasks`，不上传输出文件、摘要或进程列表；输入未取用时 CLI 自行开始的回合里的任务不归任何操作；后续回合结果之后的任务帧不让连接器重新登记、也不让 Bot 新开后续操作；排队输入并入已归后续执行的自启回合时只得到并入回执；SDK owner 结束后不再保留任务记录。Codex 与 ACP 不变。这些事实不唤醒父任务、不作完成条件，也不增加模型请求。设备协议仍为 5；无迁移，工具声明不变。
- A parent can tell an external delegation's result for this round from the activity after it and from background tasks (#843). The timeline is newest first (`order: newest_first`), so its first page holds the latest facts and `next_cursor` is a string fed back as returned and pages to older events, and an exactly full last page already returns null. This round's result is only the one published for the record's current revision, readable by the same Person from another conversation and absent while a resumed or self-started round runs or after the parent released a running round; when a native event settled it, that event carries `result: true` (a cancel or a refused resume marks none). The directory's `result_ref.revision` is the revision the result was really published at. When the first page does not hold that event, `get_tasks(id=delegation)` adds this round's `result` (the same result card, without the checkpoint); with it on the page, or on later pages, it does not, so the result text is not repeated. A terminal record's card adds `after_result` (events after the result the parent was given) and its `status_line` says how many updates arrived after the round ended; a cancelled record that then gets a self-started native turn, or a resumed run cancelled without a native result, counts from that result too. `background` lists tasks seen in a frame without an end receipt (not a claim they ran) plus the ended count, and reads `"unknown"` when the executor never publishes such facts, distinct from an empty list. The result card that wakes the parent carries `background_tasks` when the executor reported unfinished tasks with the result, and is byte-identical otherwise. In connector 0.10.6 the Claude driver reports SDK task frames as structured progress (including the SDK's own `ended`) for the turn that started the task and adds `background_tasks` to the result, without output files, summaries or process lists; tasks of a turn the CLI starts while an input of ours is not yet taken up belong to no operation; a task frame after a follow-up turn's result neither re-registers it in the connector nor opens a follow-up on the Bot; a queued input taken up inside a follow-up's self-started turn gets only its merge receipt; an ended SDK owner keeps no task records. Codex and ACP are unchanged. These facts never wake the parent, never gate completion and add no model request. Device protocol stays 5; no migration, tool declarations unchanged.
- 父任务读过外部委派本轮结果后，可以用普通 `wait(run=该委派)`（any，含默认单项）等它的下一份结果（#844）。此前已结束的委派会以旧终态在约 2 秒后立即唤醒父任务，多一次激活和付费模型请求；只等时间时，委派自行开启的后续回合结果又要等到闹钟。现在结果通知已呈现或已消费、执行者在当前连接声明 `followup`，且该连接进程声明自己仍持有这条委派某个输入的原生 owner 时，等待记下已读修订，只有更高修订的结果在下一个调度 tick 交付；回合结束、进展、后续回合开始和静默都不算。释放、会话被其他记录接管、空闲 SDK owner 消失或重连上来的进程不持有它时交付 `unknown`，空闲设备离线以一张设备离线卡告诉父任务一次。没有真实持有者（原生拒绝或从未被取用的输入、连接器进程已重启或升级）时按原终态立即交付，不会永久等待。显式 `all` 不跟进下一份结果：登记时已结束的委派以终态满足，登记时在运行的原批次照旧收齐。结果通知去掉“后台工作可能仍在继续”和“等实际信号或安排复查”，改为说明普通等待与 `all` 的这一语义。未读的新结果、Codex／ACP／旧连接器、Yuki 子任务与命令不变。本机连接器升到 0.10.5：Claude 声明 `followup`，握手与目录列出本进程持有的 owner（变化时目录先于随后的事实发出），空闲时 SDK owner 消失会告知仍持有的委派。协议仍为 5，工具声明与存储不变；无迁移、无配置。
- After a parent reads an external delegation's result, a plain `wait(run=that delegation)` (any, a single run included) now waits for its next result (#844). An ended delegation used to wake the parent with its old terminal about two seconds later, costing one more activation and paid request; waiting on a timer instead left a follow-up turn's result until the alarm. When the result notice was presented or consumed, the executor declares `followup` on its live connection and that connector process states it still holds the native owner of one of the delegation's inputs, the wait records the read revision and only a newer result is delivered, on the next scheduler tick; a turn end, progress, a follow-up starting or silence does not count. A release, another record taking the session, a lost idle SDK owner or a reconnected process that does not hold it delivers `unknown`, and an idle device going offline tells the parent once with a device-offline card. With no real holder (an input the native side refused or never took up, a restarted or upgraded connector process) the read terminal is delivered at once instead of waiting forever. An explicit `all` does not follow next results: a delegation that has ended when the wait is registered is satisfied by its terminal, and batches running at registration are collected as before. The result notice drops "background work may still be running" and "wait for a real signal or schedule a check" and states this plain-wait and `all` behaviour instead. An unread newer result, Codex/ACP/older connectors, Yuki subtasks and commands behave as before. Local connector 0.10.5: Claude declares `followup`, its hello and catalog list the owners this process holds (a change is stated by a catalog ahead of the facts that follow it), and it tells the delegation that still holds an idle SDK owner when that owner is lost. Protocol stays 5; tool declarations and storage are unchanged; no migration, no configuration.
- SQLite 语句被取消后，连接关闭前先释放 SQLAlchemy 游标，让未结束的写事务随连接关闭而回滚。修复 Bot 停机时连接器断线收尾遇到写锁、活动工具批次被取消后 Work 无法写入恢复记录的问题。无需迁移。
- A cancelled SQLite statement could retain a write lock after connection shutdown. Closing SQLAlchemy cursors first lets SQLite roll back the unfinished transaction, so connector shutdown and Work recovery after tool batch cancellation can finish their writes. No migration is required.
- 父任务被子项提问提前唤醒后，可以从 `get_tasks(id)` 复制带时区的 `at`，按原到期时间再次等待。每个可表示的 `time_due` 保留微秒和原 `due`，超出日期范围时仍可读取 `due`。调度、工具声明和存储不变。
- After a subtask wakes its parent early, the parent can copy a time from `get_tasks(id)` into a new wait. Each representable `time_due` keeps its original `due` and adds a timezone-aware `at` with microsecond precision. Out-of-range values keep `due` alone. Scheduling, tool declarations and storage are unchanged.
- Bot 接受一段本机连接器设备协议，不再一次硬切（#825）：握手此前要求协议号与 Bot 完全相等，Bot 一改协议，所有电脑在 Desktop 发版、用户点击「更新连接器」之前都连不上。现在 Bot 接受 `[MIN_CONNECTOR_PROTOCOL, CONNECTOR_PROTOCOL]`（目前都是 5），范围内的旧连接器照常连接；低于下限或高于上限才以 1008 `unsupported_connector_protocol` 拒绝，连接器照旧停在 `protocol_unsupported`。`GET /agents/v1/devices` 增 `min_connector_protocol`，供 Desktop 判断是否提示更新；连接器 runtime 的 `manifest.json` 协议号改读 `PROTOCOL_VERSION`。连接器协议与版本不变；无迁移、无配置。
- The Bot accepts a range of local-connector device protocols instead of one hard switch (#825): the handshake required the connector's protocol to equal the Bot's, so a Bot protocol change took every computer offline until Desktop shipped a connector and the user clicked "Update connector". The Bot now accepts `[MIN_CONNECTOR_PROTOCOL, CONNECTOR_PROTOCOL]` (both 5 today); an older connector inside the range connects as before, and only one below the lower bound or above the upper one is refused with 1008 `unsupported_connector_protocol`, parking at `protocol_unsupported` as before. `GET /agents/v1/devices` adds `min_connector_protocol` so Desktop can tell when to prompt for an update; the connector runtime's `manifest.json` now reads its protocol from `PROTOCOL_VERSION`. Connector protocol and version are unchanged; no migration, no configuration.
- 隐私代次变更后，`get_tasks(id)` 和自动装配对旧笔记使用相同的读取授权。查询继续显示获准的步骤、用量和等待，工作者和插件可以读回自己刚保存的笔记。历史回执保留原样，无需迁移。
- After a privacy generation change, `get_tasks(id)` and automatic context assembly apply the same rules to saved notes. Authorized steps, usage and waits remain visible. Workers and plugin turns can still read their own notes. Historical receipts remain unchanged. No migration is required.

## 4.1.0

从 4.0.2 到本版的 [120 个 PR 与功能说明](docs/releases/v4.1.0.md) 涵盖外部 Agent 委派、整机快照、记忆分层、QQ 官方 Bot、主动参与、模型回退和任务续跑。数据库升到 `0174`，连接器采用设备协议 5，升级前请阅读[迁移指南](docs/upgrade-4.1.0.md)。

See the [4.1.0 release notes](docs/releases/v4.1.0.en.md) and [upgrade guide](docs/upgrade-4.1.0.en.md). The entries below record changes in development order, including intermediate connector and API revisions.

### 开发记录

- 聊天里的整机快照与还原只限超级管理员（#816，安全修复）：聊天路径的 `computer(action=snapshot|restore)` 此前只看工具是否关闭，任何能让 Yuki 回复的群成员都可让她给整台电脑建还原点或回滚（默认 `YUKI_SANDBOX_SNAPSHOT_KEEP=1`，可先破坏再覆盖唯一还原点）；能力引擎的 `required_permissions` 只对已不存在的 `qq.` namespace 生效，是一层空转的权限门。现在执行处按当前 actor Person 核超管，与 Desktop 同一操作一致，不是超管返回 `permission_denied` 且不发往 Manager；SELF 自主轮次没有超管人物，同样不能快照或还原。删除 `required_permissions`、`AuthorityContext`、`qq.` 规则、权限目录 `permission_catalog` 与只展示它的 `/ai capabilities`（现按未知命令回复）。工具声明不变；无迁移、无配置。
- Whole-computer snapshot and restore from chat are superuser-only (#816, security fix): chat-path `computer(action=snapshot|restore)` only checked whether tools were closed, so any group member who could get a reply could make Yuki take or roll back the whole computer's restore point (with the default `YUKI_SANDBOX_SNAPSHOT_KEEP=1`, break things first and then overwrite the only restore point); the capability engine's `required_permissions` applied only to a `qq.` namespace that no longer exists, a permission gate that did nothing. The execution point now checks that the current actor Person is a superuser, as Desktop does for the same operation; otherwise it returns `permission_denied` and sends nothing to Manager. SELF turns carry no superuser Person and cannot snapshot or restore either. Removed `required_permissions`, `AuthorityContext`, the `qq.` rule, the `permission_catalog` directory and `/ai capabilities`, which only displayed it (now answered as an unknown command). Tool declarations are unchanged; no migration, no configuration.
- 成员探测没有答复时保持未知（#776）：路由的成员探测此前把任何异常都当作“不在群”，一次 OneBot 超时就判已固定的接入路由不健康，重扫候选同样落空，发送最后报 `RouteSendError("none")`。现在只有平台明确答复不是成员（OneBot `ActionFailed`、Telegram 400／403）才算非成员；超时、断连、Bot 未连接等没有答复的探测异常上抛，固定路由不动、不换账号。连接或断开时的整体对账遇到未知探测在该处停止，剩余 Space 留到下次变化。无迁移、无配置。
- A membership probe without an answer stays unknown (#776): route membership probes treated any exception as "not in the group", so a single OneBot timeout marked a pinned ingest route unhealthy, the candidate rescan failed the same way and the send ended in `RouteSendError("none")`. Only a definite platform refusal (OneBot `ActionFailed`, Telegram 400/403) now counts as not a member; a timeout, disconnect or unconnected bot raises, the pinned route stays and no other account takes over. A reconcile sweep on connect or disconnect stops at the first unknown probe and leaves the remaining Spaces for the next change. No migration, no configuration.
- QQ 官方 Bot 群 Markdown 正文自带的 `<qqbot-…>` 标签不再生效：群里带 @ 的消息以 Markdown 发送，模型复述的 `<qqbot-at-everyone />`、任意成员的 `<qqbot-at-user id=… />` 或命令按钮标签会原样生效。现在普通文字里开启 `qqbot-` 标签的 `<`（不分大小写，含空白与闭合斜杠）写成 `&lt;`，只有共同解析出的原生提及生成 `<qqbot-at-user>`，与飞书 #761 同一做法；单聊纯文字不变。QQ 客户端对 `&lt;` 的显示尚无真实账号验收。
- QQ official Bot group Markdown no longer honours `<qqbot-…>` tags inside the text: a group message with a mention is sent as Markdown, and a repeated `<qqbot-at-everyone />`, an arbitrary member's `<qqbot-at-user id=… />` or a command button tag took effect as written. The `<` that opens a `qqbot-` tag in plain text (any case, with whitespace or a closing slash) is now sent as `&lt;`, so only mentions resolved by the shared path produce `<qqbot-at-user>`, as #761 did for Feishu; private plain text is unchanged. How QQ clients display `&lt;` has not been checked on a real account.
- `LOG_LEVEL=DEBUG` 启动不再明文输出 OneBot token 与 `.env` 里的密钥：`nonebot.init` 的 DEBUG「Loaded Config」行含整份 NoneBot 配置，包括 `onebot_access_token` 与 NoneBot 从工作目录 `.env` 读到的全部键（模型密钥等）。现在 `configure_logging` 先于 `nonebot.init` 装好过滤并丢弃这一行，NoneBot 其余 DEBUG 日志照旧。无迁移、无配置。
- Starting with `LOG_LEVEL=DEBUG` no longer prints the OneBot token and `.env` secrets: the DEBUG "Loaded Config" line from `nonebot.init` held the whole NoneBot config, including `onebot_access_token` and every key NoneBot read from the working directory's `.env` (model keys and the like). `configure_logging` now installs its filter before `nonebot.init` and drops that line; NoneBot's other DEBUG logs stay. No migration, no configuration.
- Manager 回收执行输出日志不再跟随环境放下的链接（安全修复）：`prune_logs` 此前按路径遍历环境可写卷 `/var/lib/yuki-runtime` 下的执行目录，执行目录或 `state` 被换成指向 Manager 侧目录的符号链接时，其中过期的 `output-*.log` 会被 stat 并从 Manager 侧删除。现在与派发一样经已校验的目录 FD 遍历，执行目录或 `state` 是链接或不是目录时跳过，按 lstat 判断、在目录 FD 下删除。无迁移、无配置。
- Manager no longer follows links the environment planted when reclaiming run output logs (security fix): `prune_logs` walked the run directories of the environment-writable `/var/lib/yuki-runtime` volume by path, so a run directory or `state` replaced with a symlink to a Manager-side directory had its expired `output-*.log` files stat'ed and deleted on Manager's side. It now walks the same checked directory FDs as dispatch, skips a run or `state` entry that is a link or not a directory, decides by lstat and unlinks under the directory FD. No migration, no configuration.
- DeepSeek 默认搜索连接不再复制主地址里的凭据：主连接地址（含 `base_url_env` 指向的值）带用户信息（`user:pass@`）或查询串时，自动生成的 DeepSeek 搜索连接把它们照抄进 `base_url`，写入 `model_profiles.toml` 并在 `GET /admin/v1/models` 返回。现在这类地址不自动生成搜索连接，与无法确定的网关地址一样需明确配置独立搜索连接；普通地址照旧生成 `/anthropic/v1`。无迁移、无配置。
- The default DeepSeek search connection no longer copies credentials from the main address: when the main connection's address (including a value named by `base_url_env`) carried userinfo (`user:pass@`) or a query string, the derived DeepSeek search connection repeated them in its `base_url`, which was saved to `model_profiles.toml` and returned by `GET /admin/v1/models`. Such an address now derives no search connection and, like an unknown gateway path, needs an explicitly configured one; a plain address still derives `/anthropic/v1`. No migration, no configuration.
- 已绑定 Work 时本进程的第一条消息不再拿到版本 0 而无回复：重启后会话已绑定恢复中的插件或 SDK Work 时，第一条消息经 `preserve_active` 取回当前输入版本 0，轮次快照以 `coordinator_version must be positive` 拒绝，用户收不到回复。现在本进程尚无输入版本时照常开出版本 1，没有可保留的旧版本。无迁移、无配置。
- The first message of a process while a Work is bound no longer gets version 0 and no reply: after a restart, when the conversation was bound to a resumed plugin or SDK Work, the first message took the current input version 0 through `preserve_active`, the turn snapshot refused it with `coordinator_version must be positive` and the user got no reply. With no input version yet in this process the message now opens version 1, since there is no earlier version to keep. No migration, no configuration.
- 平台重投的 `/ai new` 不再取消之后新消息的在途轮次：`/ai new` 在入账前先取消会话的在途阶段，平台按至少一次重投同一条 `/ai new`（飞书 WS、QQ 官方 resume）时，重投在去重前就取消了用户下一条消息的回复。现在先在 reader 里查同一入口回执，已入账的重投走普通去重、返回 `duplicate_delivery`，不取消任何轮次。原 `/ai new` 尚未提交时就到达的重投仍会取消。无迁移、无配置。
- A redelivered `/ai new` no longer cancels the running turn of a later message: `/ai new` cancels the conversation's running stages before its event is recorded, so when a platform redelivered the same `/ai new` (Feishu WS and QQ official resume deliver at least once) the duplicate cancelled the reply to the user's next message before deduplication. A read of the same ingress receipt now comes first; a recorded redelivery takes the ordinary dedup path, returns `duplicate_delivery` and cancels nothing. A duplicate that arrives before the original `/ai new` is committed still cancels. No migration, no configuration.

- QQ 出站只把 `@全体成员` 和整词 `@all` 发成原生 @全体（#760）：此前按前缀匹配，回复里的 `@allen`、`@all_hands` 也会发出 `at qq=all`，Yuki 是管理员时全群被 @ 并消耗当日次数。现在 `@all` 后接 ASCII 字母、数字或下划线时保持文字；`@all今晚` 仍是 @全体。无迁移、无配置。
- QQ sends turn only `@全体成员` and a whole-word `@all` into a native @everyone (#760): matching was by prefix, so `@allen` or `@all_hands` in a reply also sent `at qq=all`, pinging the whole group and spending the daily quota when Yuki is an admin. `@all` followed by an ASCII letter, digit or underscore now stays text; `@all今晚` still mentions everyone. No migration, no configuration.
- 飞书/Lark 正文自带的 `<at>` 标签不再生效（#761）：模型复述的 `<at user_id="all">` 或任意 open_id 会原样进入 text 消息，被飞书当成真实提及。现在普通文字里 at 标签开头的 `<` 写成 `&lt;`，只有共同解析出的原生提及生成 `<at>`；其他 `<`、`>`、`&` 原样发送。飞书客户端对 `&lt;` 的显示尚无真实账号验收。
- Feishu/Lark no longer honours `<at>` tags inside the text (#761): a repeated `<at user_id="all">` or any open_id went into the text message as is and Feishu treated it as a real mention. The `<` that opens an at tag in plain text is now sent as `&lt;`, so only mentions resolved by the shared path produce `<at>`; other `<`, `>` and `&` are sent unchanged. How Feishu clients display `&lt;` has not been checked on a real account.
- OneBot 反向 WebSocket 先核 access token 再占用账号（#785）：未认证连接原先先占用账号，关闭期间挡住 SnowLuma 重连，拒绝原因也随账号是否在线而不同。现在 token 不对直接按 token 拒绝，不触及账号占用。
- The OneBot reverse WebSocket checks the access token before reserving the account (#785): an unauthenticated socket used to reserve the account first, blocking the SnowLuma reconnect while it closed, and its refusal differed with whether the account was online. A wrong or missing token is now refused for the token alone and never touches the reservation.
- 日志不再输出平台消息正文与账号 ID，容器日志轮转（#779）：NoneBot 为每个事件打的 SUCCESS 描述行（发送者、群号、全文，含 `/ai link` 码）在 INFO 下照常进入容器日志。现在 `configure_logging` 丢弃这一行，任何 `LOG_LEVEL` 都不输出，NoneBot 其余日志照旧；Compose 给 bot、manager、SnowLuma 设 json-file 10 MB × 5 份轮转，重建容器后生效。
- Logs no longer carry platform message bodies or account IDs, and container logs rotate (#779): NoneBot's per-event SUCCESS line (sender, group and full text, `/ai link` codes included) reached the container log at INFO. `configure_logging` now drops that line at every `LOG_LEVEL` and keeps NoneBot's other logs; Compose caps the bot, manager and SnowLuma json-file logs at 10 MB × 5 files, effective once the containers are recreated.
- 长文超过 `REPLY_HARD_MAX_MESSAGES` 条时每条仍守单条字符上限（#782）：此前超出的分段全拼进最后一条，3.6 万字在 1800 字上限下最后一条 2.5 万字。现在条数上限只决定按行分条时最多合成几条，长文按 `MAX_QQ_MESSAGE_CHARS` 继续分条。无迁移；配置项不变，说明已改写。
- Long text past `REPLY_HARD_MAX_MESSAGES` parts keeps every part within the character limit (#782): the overflow used to be joined into the last part, so 36k characters under an 1800 limit ended in a 25k-character message. The count cap now only limits how many messages chat lines are grouped into; longer text keeps splitting at `MAX_QQ_MESSAGE_CHARS`. No migration; the setting is unchanged and its description is rewritten.
- 配置完整性（#777、#778、#780）：
  - 重启配置覆盖在保存、撤销与回滚前，先把已存的全部重启覆盖连同这次改动叠到环境上，按下次启动的完整 Settings 校验，不通过就拒绝、不写入。此前只逐字段校验，缺少识图连接时 `config set vision.enabled true` 也会存成"需要重启"，下次启动直接失败；撤销 `vision.base_url` 或回滚创建它的变更同理。校验在写事务内只读一次覆盖行、在内存里完成，不读 SOUL 文件。环境后来变化导致已存覆盖失效时，启动错误点名出问题的覆盖键，不回显值。
  - `yuki setup configure` 与桌面端首配改经管理侧同一个 `ConfigFileService.save` 写 `model_profiles.toml`：以读取时的 bundle revision 做比较交换，`semantic_observation` 段与服务端 headers 按磁盘原值保留。此前重跑向导的 Web 区块会丢掉 `admin model semantic use` 存的语义路由，并覆盖确认前其他入口的修改。保存被拒时本次不写任何配置文件，向导重新读取后再确认。向导新建的模型文件权限为 0600（与管理侧保存相同；Docker 启动时 `start.sh` 会把 `webui-config` 交给运行用户）。
  - 管理侧配置项不再另写上下限，值按 Settings 与所属领域模型（`settings_domains.py`）的声明校验，与同一个值写在环境里结果一致：删除了只在管理侧存在的经验上限（例如 `reply.hard_max_messages` ≤ 20、`vision.gif_max_frames` ≤ 8、各并发 ≤ 64/32、限流 ≤ 1000/5000、保留天数 ≤ 365、看门狗与延迟上限），也补上了只在领域模型声明的下限（例如 `memory.lexical_candidate_limit` 必须 > 0，此前管理侧接受 0）。已存覆盖中环境本就拒绝的值不再生效。
  - 删除无人读取的环境键 `LLM_TIMEOUT_SECONDS`、`LLM_MAX_RETRIES`、`LOG_MESSAGE_CONTENT`、`MEMORY_EVIDENCE_COMPACTION_ENABLED`、`MEMORY_EVIDENCE_COMPACTION_BATCH_SIZE`、`PLUGIN_EXTERNAL_EVENT_CONTEXT_LIMIT`、`PLUGIN_EXTERNAL_EVENT_CONTEXT_CHARACTERS`、`VISION_LOW_CONFIDENCE_RETRY_THRESHOLD` 及对应 Settings 字段（旧 `.env` 里留着不影响启动）；`.env.example` 补上 `SUBAGENT_CONCURRENCY` 与已注释的 `WEB_ENABLED`，单测核对 `.env.example` 与 Settings 环境名一致。无迁移。
- Configuration integrity (#777, #778, #780):
  - A restart-required override is validated before it is saved, unset or rolled back: every stored restart override plus this change is applied to the environment and checked as the next startup's full Settings, and a failing change is refused without writing. Overrides used to be checked one field at a time, so `config set vision.enabled true` without a vision connection was saved as "restart required" and the next startup failed; unsetting `vision.base_url` or rolling back the change that created it did the same. The check reads the override rows once inside the writer and validates in memory without reading the SOUL file. When an environment change later invalidates a stored override, the startup error names that override key without echoing values.
  - `yuki setup configure` and the desktop first-run setup write `model_profiles.toml` through the same `ConfigFileService.save` as the admin side: compare-and-swap on the bundle revision read by the wizard, with the `semantic_observation` section and server-side headers kept as saved. Re-running the wizard's Web section used to drop the semantic route stored by `admin model semantic use` and overwrite changes made by another entry point before confirmation. A refused save writes no configuration file; the wizard rereads and asks again. A model file created by the wizard is mode 0600 (as admin saves are; on Docker `start.sh` hands `webui-config` to the runtime user).
  - Admin config entries no longer carry their own bounds: a value is validated against the Settings and owning domain model declarations (`settings_domains.py`) and gets the same result as in the environment. Admin-only empirical caps are gone (for example `reply.hard_max_messages` ≤ 20, `vision.gif_max_frames` ≤ 8, concurrency ≤ 64/32, rate limits ≤ 1000/5000, retention ≤ 365 days, watchdog and delay caps), and bounds declared only on domain models now apply (for example `memory.lexical_candidate_limit` must be > 0; admin used to accept 0). Stored overrides the environment would refuse no longer take effect.
  - Removed unread environment keys `LLM_TIMEOUT_SECONDS`, `LLM_MAX_RETRIES`, `LOG_MESSAGE_CONTENT`, `MEMORY_EVIDENCE_COMPACTION_ENABLED`, `MEMORY_EVIDENCE_COMPACTION_BATCH_SIZE`, `PLUGIN_EXTERNAL_EVENT_CONTEXT_LIMIT`, `PLUGIN_EXTERNAL_EVENT_CONTEXT_CHARACTERS` and `VISION_LOW_CONFIDENCE_RETRY_THRESHOLD` with their Settings fields (leftovers in an old `.env` are ignored); `.env.example` now lists `SUBAGENT_CONCURRENCY` and a commented `WEB_ENABLED`, and a unit test keeps `.env.example` and the Settings environment names in step. No migration.

- 晚到消息不再在已完成 Work 上留下永远 pending 的输入：私聊 Work 已提交 `completed`、activation 还没释放租约时到达的下一条消息，会在内存绑定上暂存为该 Work 的未准备输入；准备因原 Work 已是终态被拒，消息照常由新 Main 回复，但这条输入一直停在 `pending / ready=0`。重启后 `repair_abandoned_inputs` 每轮（约每 2 秒）都拿起它、得到同样的静默拒绝、再放回去，每轮多占一次 writer，`pending_oldest_seconds` 一直报它的年龄（生产输入 4294，自 2026-11-15 起）。现在准备在同一 writer 里拒绝发布时直接把它清退为 `cancelled`；live 与 repair 走同一处，已遗留的行在上线后第一轮 repair 清退。原 Work、ordinary admission、聊天事件与已付请求不动；无迁移、无配置。
- A late message no longer leaves a forever-pending input on a completed Work: the next private message arriving after the Work committed `completed` but before its activation released the lease was staged on the in-memory binding as an unprepared input of that Work; its preparation was refused because the owner is terminal, the message was still answered by a new Main, but the input stayed `pending / ready=0`. After a restart every `repair_abandoned_inputs` pass (about every 2 s) picked it up, got the same silent refusal and put it back, taking an extra writer transaction each time while `pending_oldest_seconds` kept reporting its age (production input 4294, since 2026-11-15). Preparation now cancels the input in the same writer that refuses to publish it; live and repair share that path, and a row already left behind is cancelled by the first repair pass after deployment. The original Work, ordinary admission, chat events and paid requests are untouched; no migration, no configuration.
- Dream 定时时段跑完后不再每分钟重新规划：此前调度只看有没有运行中的任务，不看本时段是否已有运行，于是每天 05:00（默认时段）那次运行一两分钟跑完后，本小时余下的每次轮询（约 66 秒一次）都重做一遍增量规划——embedding 对账、全量候选加载与解码、聚类、再开一个写事务插入运行行——最后撞上 `uq_memory_dream_runs_scheduled_slot` 被静默吞掉（生产 12-05 一小时 52 次 `sqlite_statement_failed sqlite_errorcode=2067`，每次约 6 秒，同小时工作调度 `repair_inputs` 从约 23 ms 升到 1.6–2.0 s；这些重复规划都在模型调用之前失败，没有付费调用）。现在调度先用一次索引查询判断：本时段已有运行（不论完成、部分失败还是取消）或有运行中的任务就不进入规划，替换原来那次 `active_run` 查询，每次轮询查询数不变。规划期间若另一写入方抢先占了该时段，冲突不再吞掉，记 `memory_dream_loop_failed error_category=IntegrityError`。每个时段至多一次定时运行的行为不变；无迁移、无配置。
- Dream no longer re-plans every minute after the scheduled slot finished: scheduling only checked for a running run, not whether the slot already had one, so after the daily 05:00 run (the default hour) finished in a minute or two, every remaining poll of that hour (about every 66 s) redid the whole incremental plan (embedding reconcile, full candidate load and decode, clustering, then a writer transaction to insert the run) only to hit `uq_memory_dream_runs_scheduled_slot` and have the error swallowed (production, 2026-12-05: 52 `sqlite_statement_failed sqlite_errorcode=2067` in one hour, about 6 s each, while the work scheduler's `repair_inputs` rose from ~23 ms to 1.6–2.0 s; every wasted plan failed before any model call, so nothing was paid). Scheduling now asks one indexed query first: a slot that already has a run (completed, partially failed or cancelled) or any running run means no planning; it replaces the former `active_run` query, so the per-tick query count is unchanged. A slot taken by another writer during planning is no longer swallowed and logs `memory_dream_loop_failed error_category=IntegrityError`. At most one scheduled run per slot, as before; no migration, no configuration.
- 模型管理不再经环境变量引用泄露 Bot 进程里的值（安全修复）：此前超级管理员保存一个 `model_env`／`base_url_env` 指向任意环境变量（例如 operator 令牌）的连接，`GET /admin/v1/models` 的 `resolved_profiles` 与 `/ai admin model show` 就会明文返回该值；草稿 `POST /models/test`／`/models/discover` 可自填地址并引用任意 `api_key_env`，把 sidecar、Settings 或进程环境里的密钥作为 Bearer 发往该地址。现在读取删除 `resolved_profiles`，三种 `*_env` 只显示变量名；草稿只使用同一请求原样给出的 `api_key`，没给时声明了 `api_key_env` 的草稿返回 `configuration` 且不发请求，已保存连接仍用 `{profile_id}` 把自己的密钥发往自己的地址。Yuki-Desktop 的模型页此前用 `resolved_profiles` 显示环境引用连接的实际地址与模型，需同步改为显示变量名。无迁移、无配置。
- Model administration no longer leaks Bot process values through environment indirections (security fix): a superuser could save a connection whose `model_env`/`base_url_env` named any environment variable (the operator token, for example) and `GET /admin/v1/models` (`resolved_profiles`) and `/ai admin model show` returned the value in plain text; a draft `POST /models/test`/`/models/discover` could name its own address and any `api_key_env`, sending a sidecar, Settings or process key as the Bearer to that address. Reads drop `resolved_profiles` and show only the variable names of the three `*_env` fields; a draft uses only the `api_key` given literally in the same request, and without one a draft that names an `api_key_env` returns `configuration` without sending anything; a saved connection still sends its own key to its own address through `{profile_id}`. Yuki-Desktop's model page used `resolved_profiles` to show the effective address and model of environment-indirected connections and has to show the variable names instead. No migration, no configuration.
- Manager 派发执行时不再写穿环境放下的链接（安全修复）：执行目录 `/var/lib/yuki-runtime/<run_id>` 在环境可写的卷里，此前 Manager 按路径 `mkdir`、`chmod`、写 `spec.json` 再 `chmod 0444`，环境预先把执行目录或 `spec.json` 换成指向 Manager 侧路径的符号链接（或硬链接）时，这些写入、权限与属主修改会落到 Manager 自己的文件上。现在与其他运行文件一样经已校验的目录 FD 创建执行目录与 `state`，`spec.json` 写临时文件后改名替换；执行目录是符号链接时该执行在派发前记 `failed`。`spec.json` 随共用写入改为 0644、属主与其他运行文件相同（环境内执行身份本就是 root，原 0444 不构成边界）。无迁移、无配置。
- Manager no longer writes through links the environment planted when dispatching a run (security fix): the run directory `/var/lib/yuki-runtime/<run_id>` lives in the environment-writable volume, and Manager used to `mkdir`, `chmod`, write `spec.json` and `chmod 0444` it by path, so a run directory or `spec.json` the environment had replaced with a symlink (or hard link) to a Manager-side path sent those writes, mode and owner changes to Manager's own files. The run directory and `state` are now created through checked directory FDs like the other runtime files, and `spec.json` is written to a temporary file renamed into place; a run whose directory is a symlink is recorded `failed` before dispatch. Through the shared writer `spec.json` is now 0644 with the same owner as the other runtime files (commands in the environment already run as root, so the former 0444 was no boundary). No migration, no configuration.

- 事件呈现纯函数化（[任务书](docs/history/2026-12/Yuki-事件呈现纯函数化任务书-2026-12-05.md)，迁移 0171）：一条事件在上下文里的文字只由它自身的不可变事实与渲染设置决定。此前触发消息按准备形态（引用正文、带实时缓存状态的附件索引、语音提示）冻结，轮中公共压缩后作为空洞按纯形态重渲染，字节不同，下一轮 `ProjectionConflict(selected representation is immutable)`；回复目标被检查点覆盖、Space 改名也会改变已冻结的行。现在触发按纯形态冻结，本轮资料只作为 `current_inputs` 尾部以 `#{id}>…` 接在触发之后、不冻结；回复只写 `回复:#T`，账本外引用写 `回复:账本外消息`，平台给的引用文本入库存为该事件的快照（`read_chat` 以 `quote` 返回，遗忘被引用者时清除）；主动轮原因与 `转达:` 只写事件 ID；改角色显示名或时区是显式重建原因 `renderer_settings`；轮中压缩留下的空洞在 Yuki 已于其后发言时各自成组。删除 `model_context_selections` 表、触发器、提交检查与回放，`prompt_projection_chunks` 是唯一冻结存储。私聊文件改用 `send_private_msg` 的 `file` 段，出站事件取得平台消息 ID；群文件记录上传返回的 `file_id`，用户引用时按它在同会话 Yuki 出站事件里唯一匹配（不按文件名或内容）。迁移 0171 让全部公共投影失效（每个会话下一轮从事件重建一次，一次缓存未命中），删除已选呈现，并加群文件引用查找的部分索引；检查点摘要、generation 与已付请求不动。上线前须先跑真实 Gemini 跨轮缓存实验（任务书 §6）。
- Event rendering is a pure function (task book 2026-12-05, migration 0171): an event's text in the context depends only on its own immutable facts and the renderer settings. The trigger used to be frozen in a prepared form (quoted body, attachment index with live cache state, voice prompt); after a mid-round public compaction it became a hole re-rendered in the pure form, the bytes differed, and the next turn failed with `ProjectionConflict(selected representation is immutable)`; a reply target covered by a checkpoint or a Space rename also changed frozen lines. The trigger is now frozen in its pure form and the turn material rides only in the `current_inputs` tail after it as `#{id}>…`, never frozen; replies render `回复:#T`, off-ledger quotes `回复:账本外消息` with the platform's quote text stored on the event at ingest (returned by `read_chat` as `quote`, cleared when the quoted person is forgotten); proactive causes and `转达:` name only event IDs; a change of character display name or timezone is an explicit `renderer_settings` rebuild; holes left by a mid-round compaction that Yuki has since answered keep their own groups. `model_context_selections` is removed with its trigger, commit checks and replay; `prompt_projection_chunks` is the only frozen store. Private files are sent as a `send_private_msg` `file` segment so the outbound event gets the platform message ID; group files record the upload's `file_id`, and a user's quote resolves through it to the unique Yuki outbound event of the same Conversation (never by name or content). Migration 0171 invalidates every public projection (each Conversation rebuilds once from its events, one cache miss), drops the selected representations and adds a partial index for the group file quote lookup; checkpoint summaries, generations and paid requests are untouched. The real Gemini cross-turn cache experiment (task book section 6) must run before deployment.

- 撤回“Yuki 自己发出的消息以 user 侧事件呈现”（#749）：Gemini 适配器合并相邻 user Content，整段公共历史变成一个 user Content，Gemini 每轮首个请求的跨轮隐式缓存全部失效。Yuki 行恢复为 assistant；迁移 0170 把已冻结公共窗口与已选呈现中全部为出站事件的行改回 assistant，只改角色（[任务书](docs/history/2026-12/Yuki-出站消息统一投影任务书-2026-12-02.md) §9）。
- Reverted "Yuki's own sent messages as user-side events" (#749): the Gemini adapter merges adjacent user Contents, so the whole public history became one user Content and every turn's first Gemini request lost its cross-turn implicit cache. Own lines are assistant again; migration 0170 returns frozen windows and selected representations whose events are all outbound to assistant, role only.

- 已配对的 Work 唤醒改从当前公共组合开始（[任务书](docs/history/2026-12/Yuki-Work唤醒公共前缀重组任务书-2026-12-02.md) 方案 D，依赖 #746 的轮中公共压缩）：此前唤醒一律沿原链追加（#646），原链前缀是建链时的组合，越线时公共压缩不合格、只能买执行压缩；原链只有这个 Work 自己用，唤醒间隔多在缓存寿命以外，链还带着旧公共历史与全部私有往返一直变长（生产 14 天 245 次唤醒、66 次执行压缩、0 次公共压缩，一个 Work 的链长到约 71 万 token）。现在原响应已配对、不是 Provider 暂停重放、不是子 Work 的根 Work 唤醒，走现有 `rebase_business`：当前公共组合 + 本次运行资料 + 最后一轮未观察工具轮（可移植证据，带原调用键）+ Work 材料（含执行检查点），不按协议区分。尚未结清的原调用、暂停重放与子 Work 仍沿原链。名称、SOUL 与常驻记忆因此在下一次唤醒生效；唤醒后模型不再逐字看到更早各轮工具往返，回执仍可查。不重放已付请求、原执行 ID、预算、回执、来源与隐私核验不变；无迁移、无配置。
- A paired Work wake now starts from the current public composition (task book 2026-12-02, option D; depends on the mid-turn public compaction from #746): wakes used to append to the original chain (#646), whose prefix is the composition at chain creation, so public compaction never qualified and only execution compaction could be bought; the prefix was used by that Work alone, mostly expired between wakes, and kept growing with old public history and every private round (production, 14 days: 245 wakes, 66 execution compactions, 0 public ones, one chain reached ~710k tokens). A root Work wake whose original response is paired, outside Provider pause replay and outside child Works, now takes the existing `rebase_business`: current public composition + this activation's runtime data + the last unobserved tool round (portable evidence with its original call keys) + Work material (including the execution checkpoint), on every protocol alike. Unsettled original calls, pause replay and child Works keep their original chain. Name, SOUL and resident memory therefore take effect on the next wake; earlier tool rounds are no longer replayed verbatim after a wake, their receipts stay queryable. No paid request is replayed; original execution IDs, budgets, receipts, source and privacy checks are unchanged; no migration, no configuration.

- 轮中越过整理触发值时不再每个工具轮都重买执行压缩（[任务书](docs/history/2026-12/Yuki-执行压缩反复触发修复任务书-2026-12-02.md)）：请求带 Provider 原生 continuation（Responses、DeepSeek、Gemini、Claude Messages 每次都带）时，公共压缩此前一律不可用。公共历史略低于触发值时，几个工具轮就越线，执行压缩只整理很小的私有尾，留下的公共历史又刚好低于触发值，于是每个工具轮都再买一次（生产 12-02 一个私聊 42 次执行压缩、0 次公共压缩），下一轮仍从未整理的公共历史开始。现在有获准未覆盖的公共片段时，越线的这一轮先做一次公共压缩；和执行压缩一样换新链，本轮已配对的原生工具轮转为可移植证据（原调用 ID、工具、参数、结果与最近一轮的原调用键），加密推理与思考签名随旧链退出。同时修复 Work 轮中采用公共压缩后派发日志里两份 projection 发布按同一旧 revision 准备、Work 以 `ProjectionConflict` 失败的问题（此前只有不带 continuation 的 Chat Completions 会走到）。执行压缩的“降不到触发值以下就不买”规则与硬容量行为不变；Work 唤醒沿原链续跑时公共前缀与当前组合不一致，仍只走执行压缩。
- Execution compaction is no longer bought again on every tool round once a round crosses the compaction trigger (task book 2026-12-02): a request carrying a provider continuation (always the case on Responses, DeepSeek, Gemini and Claude Messages) could never use public compaction. With the public history just under the trigger, a few tool rounds crossed it, execution compaction summarised only the small private tail, the remaining public history landed just under the trigger again, and every round bought another one (42 execution and 0 public compactions in one private conversation on 2026-12-02), while the next turn started from the same uncompacted history. Now a round that crosses the trigger while uncovered public fragments remain takes one public compaction; like execution compaction it starts a new chain and this turn's paired native tool rounds continue as portable evidence (original call IDs, tools, arguments, results and the last round's call keys), encrypted reasoning and thought signatures retiring with the old chain. Also fixed: adopting a public compaction inside a Work round put two projection publications prepared against the same old revision into one dispatch journal, failing the Work with `ProjectionConflict` (previously reachable only on Chat Completions without a continuation). The execution-compaction rule (no purchase when it cannot get below the trigger) and hard-capacity behaviour are unchanged; a Work wake that resumes its original chain still has a public prefix that differs from the current composition and keeps using execution compaction only.

- 本机连接器源码 **0.9.9**（#647 D1，所有者 2026-11-23 批准，[任务书](docs/history/2026-11/Yuki-委派范围组合命令与工具说明任务书-2026-11-22.md) §12；**未发布**，需另行发布并在 Desktop 更新后生效）：委派范围的 `commands` 不含 `*` 时，命令在每一处 `&&`、`||`、`;` 切开（引号内的也切），每段都命中前缀、或正好是 `cd` 到 `write_paths` 内的绝对目录（解析符号链接，不含 `..`、`~`、通配符、反斜杠）时整条算范围内，`cd /项目 && pytest -q`、`pytest; git status` 不再作为卡片回到父任务。管道、重定向（含 `2>&1`）、`$`、反引号、换行、后台 `&`、子 shell、空段、以反斜杠结尾的段与 `shlex` 解析不了的命令仍判外；相对目录的 `cd` 判外（shell 的实际目录与 `CDPATH` 连接器不知道）；命令末尾的换行和首尾的 Unicode 空白不再被去掉。Codex 的命令审批是 `/bin/zsh -lc '<脚本>'` 包装后的整条命令，此前前缀一律匹配不到；Codex 驱动现在识别正好 `<bash|zsh|sh> -lc <脚本>`（裸名或系统目录下的绝对路径）的包装后按脚本分段判断，形态不完全符合判外，已在真实 codex-cli 0.169.0 上确认 `cd <写入路径> && ls` 不再上报。`*` 不变。`start_subtask` 的范围说明同步改写，工具清单缓存失效一次。真实 shell（bash、zsh、dash、sh）差分测试在固定语料上没有观察到越出前缀或 `write_paths` 的执行，这不是安全证明；别名、函数、`chpwd` 钩子、PowerShell 与 cmd.exe 不在覆盖内。
- Local connector source **0.9.9** (#647 D1, approved by the owner on 2026-11-23; **not released**, takes effect only after a separate release and a Desktop update): under a delegation scope whose `commands` lack `*`, a command is cut at every `&&`, `||` and `;` (inside quotes too) and is inside when every segment matches a prefix or is exactly `cd` to an absolute directory inside `write_paths` (resolved through symlinks; no `..`, `~`, globs or backslashes), so `cd /project && pytest -q` or `pytest; git status` no longer return to the parent Work as cards. Pipes, redirections (`2>&1` included), `$`, backticks, newlines, background `&`, subshells, empty segments, a segment ending in a backslash and commands `shlex` cannot parse stay outside; a relative `cd` is outside (the connector knows neither the shell's actual cwd nor `CDPATH`); a trailing newline and surrounding Unicode whitespace are no longer stripped. Codex sends a command approval as the full `/bin/zsh -lc '<script>'` wrapper, which no prefix ever matched; the Codex driver now recognises exactly `<bash|zsh|sh> -lc <script>` (bare or an absolute path in a system directory) and judges the script by segments, a malformed wrapper being outside; on a real codex-cli 0.169.0 `cd <write path> && ls` is no longer reported. `*` is unchanged. The `start_subtask` scope description follows, invalidating the tool-list cache once. A real-shell differential test (bash, zsh, dash, sh) observed no execution outside the prefixes or `write_paths` on its fixed corpus, which is not a proof of safety; aliases, functions, `chpwd` hooks, PowerShell and cmd.exe are not covered.

- 删除 Code Mode（#573，迁移 0167，主工具合同 41）：`execute_code`／`lookup_tools`、Monty worker、`codemode` 镜像与 `docker-compose.codemode.yml`、Code 专用 seccomp/AppArmor 策略和 CI 的 native job 一并移除，主 Agent 始终直接声明完整工具清单。`CODE_MODE_*` 环境变量不再读取；迁移 0167 删除组合子调用的三个索引，已结算的 `code_composition` 回执保留原行；`/healthz` 的 `main_agent_manifest` 去掉 `mode` 与 `model_tool_count`。
- Code Mode removed (#573, migration 0167, main tool contract 41): `execute_code`/`lookup_tools`, the Monty worker, the `codemode` image and `docker-compose.codemode.yml`, the Code-only seccomp/AppArmor policies and the native CI job are gone; the Main Agent always declares the full tool manifest directly. `CODE_MODE_*` environment variables are no longer read; migration 0167 drops the three composition-child indexes, and settled `code_composition` receipts keep their original rows; `/healthz` `main_agent_manifest` drops `mode` and `model_tool_count`.

- 本机连接器源码 **0.9.8**（委派安全修复；**未发布**，需另行发布并在 Desktop 更新后生效）：收窄的范围不再被用户自己的 allow 规则越过。Claude 委派的 `permissions.ask` 覆盖加入 MCP 工具（`mcp__*`），用户 allow 的 MCP 工具也经连接器，作为请求上报（范围不授予 MCP 工具）；此前它们不经回调直接执行。ACP 委派在 `session/new`／`load`／`resume` 的 `_meta.claudeCode.options.settings` 中带上同一 `ask` 覆盖，claude-agent-acp 的 `default` 模式下用户 allow 的命令与 MCP 工具因此都发 `request_permission`，由连接器按范围判断；其他 ACP Agent 忽略该 `_meta`。连接器持有的、开时没带覆盖的 ACP 会话（无范围或完全范围）遇到收窄的范围返回 `scope_conflict`。无范围与完全范围行为不变。已用 Claude Code 2.1.323 与 claude-agent-acp 0.108.0 实测修复前后。Bot 无需改动。
- Local connector source **0.9.8** (delegation security fix; **not released**, takes effect only after a separate release and a Desktop update): a narrowed scope is no longer bypassed by the user's own allow rules. A Claude delegation's `permissions.ask` override now covers MCP tools (`mcp__*`), so a user-allowed MCP tool goes through the connector and is reported (a scope never grants MCP tools); previously it ran without the callback. An ACP delegation now sends the same `ask` override in `_meta.claudeCode.options.settings` on `session/new`/`load`/`resume`, so in claude-agent-acp's `default` mode user-allowed commands and MCP tools raise `request_permission` and are judged against the scope; other ACP agents ignore that `_meta`. An ACP session the connector holds without the override (opened unscoped or with a full scope) refuses a narrowed scope with `scope_conflict`. Unscoped and full scopes are unchanged. Observed before and after the fix with Claude Code 2.1.323 and claude-agent-acp 0.108.0. No Bot change.

- 本机连接器源码 **0.9.7**（委派安全修复；**未发布**，需另行发布并在 Desktop 更新后生效）：ACP 委派的范围记在会话上，detach（带不带 `release`）不再删除它；连接器代为执行的 `terminal/create` 与 `fs/write_text_file` 在该回合余下部分、之后 Agent 自行开启的回合里仍按范围检查，直到会话关闭或下一次 prompt 换成自己的范围。权限请求的自动批准仍要有持有该回合的委派。此前 Yuki 的 prompt 运行中 detach 会立刻删掉范围，而会话要等回合结束才关闭，这期间（以及不带 `release` 时之后的回合）这两种回调不做检查，直接执行。Bot 无需改动。
- Local connector source **0.9.7** (delegation security fix; **not released**, takes effect only after a separate release and a Desktop update): an ACP delegation's scope now belongs to its session, so a detach (with or without `release`) no longer drops it; connector-run `terminal/create` and `fs/write_text_file` callbacks stay confined to it for the rest of the turn and in later agent-initiated turns, until the session closes or the next prompt brings its own scope. Auto-approving permission requests still needs a delegation that owns the turn. Previously a detach during Yuki's prompt dropped the scope at once while the session closed only after the turn, so in that window (and, without `release`, in later turns) those callbacks ran unchecked. No Bot change.

- 本机连接器源码 **0.9.6**（委派安全修复；**未发布**，需另行发布并在 Desktop 更新后生效）：Codex `fileChange` 自动批准同时核对各项改动的源 `path` 与 `kind.move_path` 目的地，`path`、`kind`、`kind.type`、`move_path` 形状不对时上报（不是完整的 `FileUpdateChange` 校验，非 null 的 `grantRoot` 仍经 `str()` 转换判断，空字符串与非字符串可能获批），系统解析不了的路径（`~不存在的用户`、NUL）判在范围外；此前源在范围内、目的地在范围外的移动会被自动批准，部分畸形改动让那条审批既不回答也不上报。Codex `item/permissions/requestApproval` 的回答只发送 `scope: "turn"`（decline／cancel 优先，发原生空授予；否则 `scope` 非 `turn` 返回 `turn_only`；再按随包的 codex-cli 0.169.0 schema 校验，整数严格、`uint` 限 64 位，不合格返回 `response_required`，请求保持等待；通过后补齐 `scope: "turn"` 发送）；此前 `scope: "session"` 与不合 schema 的回答原样转发。ACP `fs/read_text_file`／`fs/write_text_file` 的相对 `path` 与 `terminal/create` 的相对 `cwd` 返回 `invalid_params`；此前它们按会话 cwd 判断范围、却相对连接器进程的工作目录读写和启动。ACP 委派在 detach 时删除范围的缺陷**仍未修复**。连接器显式依赖 `jsonschema`（原已随 `claude-agent-sdk` 安装）。Bot 无需改动。
- Local connector source **0.9.6** (delegation security fixes; **not released**, takes effect only after a separate release and a Desktop update): Codex `fileChange` auto-approval checks each change's source `path` and its `kind.move_path` target and reports changes whose `path`, `kind`, `kind.type` or `move_path` is malformed (not a full `FileUpdateChange` validation; a non-null `grantRoot` is still judged after `str()`, so an empty string or a non-string can be approved); paths the OS cannot resolve (an unknown user's `~user`, NUL) count as outside, where previously a move from inside the scope to outside it was auto-approved and some malformed changes left that approval neither answered nor reported. Answers to Codex `item/permissions/requestApproval` are sent with `scope: "turn"` only (decline/cancel first send the native empty grant; otherwise a scope other than `turn` is refused with `turn_only`; then the answer is validated against the shipped codex-cli 0.169.0 schema, with strict integers and 64-bit `uint`, and refused with `response_required` when invalid, leaving the request pending; a valid answer is sent with `scope: "turn"` filled in); previously `scope: "session"` and schema-invalid answers were forwarded. A relative ACP `fs/read_text_file`/`fs/write_text_file` `path` or `terminal/create` `cwd` is refused with `invalid_params`, where previously it was judged against the session's cwd but resolved against the connector process's directory. The ACP defect where a detach drops the delegation's scope is **still not fixed**. The connector now declares `jsonschema` (already installed through `claude-agent-sdk`). No Bot change.

- 本机连接器 **0.9.4**（通用 ACP 驱动）：Agent 在 `initialize` 中声明 `_session/steering` 扩展（codex-acp 2.9.0、claude-agent-acp 0.109.1）时实例声明 `steer`，`message_task(mode=steer)` 进入 Yuki 正在进行的回合，回执与 Codex 的 steer 一致；Agent 已结束该回合时返回 `turn_not_running`（未执行），不会另开回合；未声明时 steer／queue 仍不支持、回合中再发 prompt 仍是冲突。拒绝不再按选项 ID `cancel` 推断“结束整个回合”（删除 `reject_ends_prompt`），以 Agent 实际返回为准：codex-acp 的回合以 `stopReason: cancelled` 结束，Gemini CLI 等只让该工具失败、回合继续；交还时对无人接收的等待发出的 `deny` 现在选 Agent 自己的一次性 reject，此前在 ACP 上返回 `invalid_option`。没有 `session/list` 的 Agent（Gemini CLI）释放或进程重启后可以续接：用 journal 中会话创建时记录的 cwd（prompt 回执新带 `cwd`），此前返回 `cwd_unknown`；范围判断不变，不因续接扩大写入范围。ACP Python SDK 升到 1.0.0。Bot 无需改动；**发布后需所有者在 Desktop 点击「更新连接器」才生效**。
- Local connector **0.9.4** (generic ACP driver): an agent advertising the `_session/steering` extension in `initialize` (codex-acp 2.9.0, claude-agent-acp 0.109.1) is declared `steer`; `message_task(mode=steer)` joins Yuki's running turn with the same receipt as a Codex steer, and a turn the agent already ended returns `turn_not_running` (not executed) instead of starting another turn; without the extension steer/queue remain unsupported and a prompt during a running turn still conflicts. A rejection is no longer read from the option ID `cancel` as ending the whole turn (`reject_ends_prompt` is removed): what the agent reports decides, so codex-acp ends the turn with `stopReason: cancelled` while Gemini CLI and others fail only that tool and carry on; a release's `deny` of a wait nobody received now selects the agent's own one-time reject instead of failing with `invalid_option`. Agents without `session/list` (Gemini CLI) can resume after a release or a process restart, using the cwd recorded in the journal when the session was created (prompt receipts now carry `cwd`) instead of failing with `cwd_unknown`; scopes are judged as before, so resuming never widens what may be written. ACP Python SDK 1.0.0. No Bot change; **takes effect once the owner clicks "Update connector" in Desktop after release**.

- 长任务中途不再每个工具轮都重做执行压缩（#646）：软触发下，执行压缩先用触发时的同一本地估值核算整理后的下一请求（初始材料、必留的未观察工具轮与当前检查点大小），只有能降到触发值以下才派发；做不到就沿原链继续本轮，下一轮开头再走公共压缩。硬容量不足时行为不变（Work 仍以 `model_request_capacity` 挂起）。此前 Responses 轮中只能走执行压缩，判断只看尾部有没有 assistant／工具条目，必留部分本身已高于触发值时每次请求都多买一次只省 1–2k token 的摘要。
- Long tasks no longer redo execution compaction on every tool round (#646): under the soft trigger, execution compaction first estimates the following request with the same local estimate the trigger uses (initial material, the mandatory unobserved tool round and the current checkpoint's size) and is dispatched only when that falls below the trigger; otherwise the round continues on its original chain and the next turn starts with a public compaction. Hard capacity is unchanged (a Work is still suspended with `model_request_capacity`). Previously a Responses round could only use execution compaction and the check only asked whether the tail held an assistant/tool entry, so once the mandatory part alone exceeded the trigger every request bought another summary that saved 1–2k tokens.

- 模型请求连接超时与断连分类（[fallback 链任务书](docs/history/2026-11/Yuki-模型fallback链任务书-2026-11-23.md) §9 Q12）：Profile 新增可选 `connect_timeout_seconds`，只限建立连接（TCP、TLS、代理隧道内的 TLS），未设置取 10 秒且不超过 `timeout_seconds`，回复等待仍按 `timeout_seconds`；连接阶段失败按原有传输重试；Responses 遇到代理拒绝 CONNECT（`ProxyError`，请求确定未到上游）也同样重试，此前直接失败。该字段不进入 Profile revision，上线与调整都不让持久 Work 换链。此前 600 秒的 `timeout_seconds` 同时用作连接超时，代理故障时一次逻辑调用最长约 30 分钟才失败。Responses 回复中途断开（`RemoteProtocolError`、`ReadError` 等）不再以裸 httpx 异常冒出，统一为 `LLMUnavailableError` 并只发一次：原生工具请求改为 `LLMNativeToolError`、journal 停在 `dispatched`、不自动重放；普通请求与读超时一致（journal `paired`，Work 可重试）。
- Model connect timeout and dropped-reply classification (fallback task book §9 Q12): Profiles gain optional `connect_timeout_seconds`, limiting only connection setup (TCP, TLS, TLS through a proxy tunnel); unset means 10 s, never above `timeout_seconds`, and reply waits keep `timeout_seconds`. Connect failures follow the existing transport retries; Responses now also retries a proxy that refuses CONNECT (`ProxyError`, the request never reached the provider) instead of failing at once. The field is excluded from the Profile revision, so deploying or tuning it keeps persistent Work chains. Previously the 600 s `timeout_seconds` was also the connect timeout, so a dead proxy took up to about 30 minutes per logical call. A Responses reply cut mid-way (`RemoteProtocolError`, `ReadError`, ...) no longer escapes as a bare httpx exception: it becomes `LLMUnavailableError` after its single attempt; provider-native requests turn into `LLMNativeToolError` with the journal kept at `dispatched` and no automatic replay, plain requests match read timeouts (journal `paired`, retryable Work).

- 模型调用记录区分 Main 与 compact（#649，迁移 0161）：`model_invocations` 新增 `request_kind`（`main`／`execution_compact`／`public_compact`）与 `request_chain_id`，`model_phases` 诊断带同样两项。compact 请求记被压缩的旧链，其后的 Main 记新链，可经 Work journal 的 `chain_links` 关联到 Work。只加观测字段：发给模型的正文、请求头和前缀缓存不变（E2E 比对改动前后的上游请求摘要一致）。其他任务和历史行为 NULL。此前 compact 与 Main 都只记作 `chat_agent`，缓存失效只能靠诊断里碰巧留下的请求体推断。
- Model invocation records tell Main from compact requests (#649, migration 0161): `model_invocations` gains `request_kind` (`main`/`execution_compact`/`public_compact`) and `request_chain_id`, and `model_phases` diagnostics carry both. A compact request records the chain it compacts and the following Main request the new chain, which the Work journal's `chain_links` ties to the Work. Observation only: the request body, headers and prompt-cache prefix are unchanged (the E2E compares provider request digests before and after). Other tasks and historical rows stay NULL. Previously compact and Main were both just `chat_agent`, so cache misses could only be inferred from request bodies that diagnostics happened to keep.

- 本机连接器源码 **0.9.5**（#648、D5，[任务书](docs/history/2026-11/Yuki-委派范围组合命令与工具说明任务书-2026-11-22.md)；**未发布**，需另行发布并在 Desktop 更新后生效）：委派范围的 `commands` 不含 `*` 时，Codex 命令审批只有 `kind` 缺省或为 `command` 才可能按前缀自动批准，`writeStdin`（往已在运行的终端写输入）、`humanCommand` 及其他取值改为卡片上报；`*` 范围不做 `kind` 检查，其余条件不变。此前前缀命中即自动批准，等于把“程序带任意参数”扩大成“程序加任意交互输入”。`start_subtask` 的范围说明按现行判定写准：去掉首尾空白后须等于前缀或以“前缀加一个空格”开头，含 shell 控制符的（引号内、`2>&1` 也算）只有 `*` 才算范围内；命令前缀不约束 `write_paths`（Claude 批准后以本人权限运行，Codex 批准只是同意那一次请求，ACP 看 Agent 自己的沙箱）；ACP 没给一次性允许选项时范围内也上报，连接器代开的终端与文件写入范围外直接拒绝。判定本身不变，`commands` 不含 `*` 时组合命令照旧不算范围内（#647 未放宽）。三处已知授权缺陷（ACP 在途回合释放后回调不受范围约束、Codex 文件移动不查目的地、Codex 权限卡可转发会话级授权）不在本条范围内，正在独立修复（计划连接器 0.9.6），修好之前相应保护不成立。
- Local connector source **0.9.5** (#648, D5; **not released**, takes effect only after a separate release and a Desktop update): under a delegation scope whose `commands` lack `*`, a Codex command approval is auto-approved by prefix only when its `kind` is absent or `command`; `writeStdin` (input to a running terminal), `humanCommand` and any other kind are reported as cards; under `*` the kind is not checked and the other conditions are unchanged. Previously a matching prefix approved them too, stretching "this program with any arguments" to "this program with any interactive input". The `start_subtask` scope description now states the existing check: after stripping surrounding whitespace a command must equal a prefix or start with the prefix plus one space, and one containing shell control (inside quotes and `2>&1` included) is inside only under `*`; a prefix does not confine `write_paths` (Claude runs an approved command under the user's account, a Codex approval only consents to that one request, ACP depends on the agent's own sandbox); an ACP request without a one-time allow option is reported even inside the scope, and connector-run terminals and file writes outside it are refused. The check itself is unchanged and, without `*`, combined commands are still outside the scope (#647 not relaxed). Three known authorization defects (ACP callbacks unscoped after a mid-turn release, Codex file moves without a destination check, Codex permission cards forwarding session-wide grants) are outside this entry and being fixed separately (planned for connector 0.9.6); those protections do not hold until then.

- 本机连接器 **0.9.3**：委派的工作目录可以写成 `~/…`，连接器在本机展开为本人主目录后再交给 Claude、Codex 或 ACP Agent。此前 Yuki 委派 `cwd: "~/Developer/personal"` 时 Claude SDK 把 `~` 当字面目录，报 `CLIConnectionError`（工作目录不存在），委派没有启动。
- Local connector **0.9.3**: a delegation's working directory may be written as `~/…`; the connector expands it to the user's home before handing it to Claude, Codex or an ACP agent. Previously `cwd: "~/Developer/personal"` made the Claude SDK look for a literal `~` directory and fail with `CLIConnectionError`, so the delegation never started.

- 委派与浏览可以用原生会话 ID：`start_subtask(executor={agent}, session=…)` 与 `get_tasks(agents={agent, session})` 在给出 Agent 时也接受该 Agent 下的原生会话 ID（如 Claude 的会话 ID），记录仍保存内部 ID；不给 Agent 时仍只认内部 ID。此前用户直接给出原生会话 ID 时会报 `external_agent_not_found`。
- Delegation and browsing accept native session IDs: with an `agent` given, `start_subtask(session=…)` and `get_tasks(agents={agent, session})` also resolve that agent's native session ID (such as a Claude session ID) and keep storing the internal ID; without an agent only the internal ID is accepted. Previously a native ID handed over by the user failed with `external_agent_not_found`.

- 委派默认按原生完全访问运行（[任务书](docs/history/2026-11/Yuki-委派原生完全访问任务书-2026-11-20.md)，本机连接器 **0.9.2**）：`start_subtask` 委派省略 `scope` 时填入完全访问 `{"write_paths": ["/"], "network": true, "commands": ["*"]}` 并随记录保存，不再取决于模型是否照提示传参；连接器对这样的完全范围不再收窄：Claude 以 `auto` 权限模式打开、不再强制 Bash／编辑等逐条询问（SendMessage 仍上报），Codex 线程改为 `dangerFullAccess`＋审批 `never` 并在 Yuki 回合后恢复原设置，ACP 保留 Agent 自己的模式；auto 模式仍上交的请求由连接器批准。收窄的范围行为不变。此前即使给了完全范围，Claude 仍以默认模式加 `ask` 覆盖运行、Codex 仍在 `workspaceWrite`＋`on-request` 沙箱里。**Bot 上线后、在 Desktop 更新连接器到 0.9.2 之前，委派仍按 0.9.1 自动批准范围内请求（原生模式不变）**；未声明 `scope` 的连接器上，省略 `scope` 的委派也返回 `connector_outdated`。
- Delegations run in the native agents' full-access modes by default (local connector **0.9.2**): a `start_subtask` delegation without `scope` gets full access `{"write_paths": ["/"], "network": true, "commands": ["*"]}`, stored with the record, so the default no longer depends on the model following the prompt; for such a full scope the connector narrows nothing: Claude opens in permission mode `auto` without the forced ask for Bash/edits (SendMessage is still reported), the Codex thread gets `dangerFullAccess` with approvals `never` and its own settings back after Yuki's turn, and ACP keeps the agent's own mode; whatever auto mode still escalates is approved by the connector. Narrower scopes are unchanged. **Until the connector is updated to 0.9.2 in Desktop, delegations keep 0.9.1's in-scope auto-approval without the native modes**; on a connector that declares no `scope`, a delegation without `scope` is refused with `connector_outdated` too.

- 本机连接器 **0.9.1**：委派范围的 `commands` 含 `*` 时表示所有命令，带 `&&`、管道等 shell 控制符的命令也在范围内，不再逐条上报；不放宽 `write_paths` 与 `network`。此前 `*` 被当作字面前缀，导致授予“所有命令”的委派每条 Bash 都回到父任务确认。
- Local connector **0.9.1**: `*` in a delegation scope's `commands` now grants every command, including ones with shell control such as `&&` or pipes, instead of being read as a literal prefix that matched nothing; `write_paths` and `network` are unchanged.

- 提示里的 Yuki 自己按当前角色名显示：群友原生 @ 她时正文渲染为 `@Yuki`，提及字段保留原显示名（如 `Yuki(显示为Agent)`），她自己发出的消息署名也用角色名，不再是群名片或兜底的 “Agent”。修复上下文压缩后自己的发言所剩无几时，她认不出 “@Agent” 是在叫自己而连续不回复的问题。其他成员、同名成员与普通 `@文字` 照原快照；入账数据不变。
- Yuki herself now reads under the current character name in prompts: a native @ of her renders as `@Yuki` with the original display name kept in the mention field (e.g. `Yuki(显示为Agent)`), and her own lines are signed with that name instead of the group card or the fallback "Agent". This fixes her going silent after a compaction left few of her own lines, when she no longer recognised "@Agent" as herself. Other members, same-named members and literal `@text` keep their snapshots; stored events are unchanged.

- 记忆提取同样知道谁是 Yuki：提取输入带 `bot_name`，群友原生 @ 她的正文渲染为 `@Yuki`，她自己的消息署名用角色名。此前生产里有 155 条有效记忆把她记成 “Agent”（如「ErrorAila 在本群称呼 Agent 为『妈妈』」）。新引用可摘自入库原文或渲染文；已有记忆不改写。
- Memory extraction now also knows who Yuki is: its input carries `bot_name`, native mentions of her render as `@Yuki`, and her own lines carry the character name. Production had 155 active facts calling her "Agent". New quotes may come from the stored or the rendered text; existing facts are not rewritten.

- 外部 Agent 是子任务的执行者（第二阶段，[任务书](docs/history/2026-11/Yuki-外部Agent委派与协作第二阶段任务书-2026-11-18.md)；工具合同 **40**，Client API revision **14**，迁移 **0159**，本机连接器 **0.9.0**，设备协议 **5**）：删除 `use_coding_agent`／`get_coding_agents`，本机 Claude、Codex、ACP Agent 经 `start_subtask` 的 `executor` 委派（delegate）、观察（observe，只看不答）或接手（takeover，仅在用户明确要求时）；委派时固定范围（可写目录、联网、无需确认的命令），范围外的请求以卡片回到父任务，由 Yuki 批准、拒绝或问用户；委派记录没有 Yuki 模型循环，进展只入时间线，只有请求、终态与执行者消失才唤醒父任务；Desktop「等你回答」由服务器直接结算到原生请求。设备协议 5 一次硬切：回执作为可重传事件到达，服务器结算后才 ACK；**Bot 上线后、在 Desktop 点击「更新连接器」到 0.9.0 之前，本机连接不可用**。
- External agents are subtask executors (phase 2; tool contract **40**, Client API revision **14**, migration **0159**, local connector **0.9.0**, device protocol **5**): `use_coding_agent`/`get_coding_agents` are removed; local Claude, Codex and ACP agents are delegated to (delegate), observed (observe, never answers) or taken over (takeover, only on explicit request) through `start_subtask`'s `executor`, with a scope fixed at delegation; out-of-scope requests come back to the parent as cards; delegation records run no Yuki model loop, progress stays on the timeline and only requests, terminal results and lost executors wake the parent; Desktop answers settle directly to the native request. Device protocol 5 is a hard switch: receipts are retransmitted events acknowledged after settlement; **local connections are unavailable from the Bot upgrade until the connector is updated to 0.9.0 in Desktop**.

- 本机编码 Agent 不再占住工作（防卡第一阶段；工具合同 39，Client API revision 13，本机连接器 **0.8.0**，设备协议仍为 4）：`use_coding_agent` 的所有动作登记后立即返回，写出、设备回复与结算由服务器承接，设备不读不答也不会让群聊或私聊等待（`list` 与会话级 `get` 仍是等设备回复的在线读）；回复丢失只在重连后按原 ID 查证，绝不重发；离线或设备无原记录时可显式 detach 只解除工作关系。Claude 会话自行开启的回合期间新 prompt 直接冲突；新增 `queue`（落点由 Claude 决定、不可撤回，不是 steer）；无人接收的权限等待只上传工具名等元信息，只能 deny。工作步骤按原调用分类（`kind`／`tool`／`action`／`detail`），不再大量显示“其他”。回复走事件流（设备协议 5）、自发回合的因果归属、权限唤醒、跨 Work 完整归属与步骤上的实时 Agent 状态留待第二阶段。
- Local coding agents no longer hold a Work (anti-stall phase 1; tool contract 39, Client API revision 13, local connector **0.8.0**, device protocol still 4): every `use_coding_agent` action returns once registered; writing, the device answer and its settlement belong to the server, so a silent device never stalls a group or private chat (`list` and session-level `get` remain online reads that wait for the device). A lost answer is only read back by its original ID after reconnect, never resent; an explicit detach can end the Work relationship while the device is offline or has no record. A turn Claude starts by itself makes a new prompt conflict; new `queue` appends input whose landing Claude decides (not withdrawable, not steer); waits nobody receives upload only metadata such as the tool name and accept deny only. Work steps are classified by the original call (`kind`/`tool`/`action`/`detail`) instead of mostly "Other". Answers as events (device protocol 5), causal ownership of self-started turns, permission wake-ups, full cross-Work ownership and live agent state on steps are left to phase 2.

- Computer Use（[任务书](docs/history/2026-11/Computer-Use任务书-2026-11-15.md)，工具合同 38，本机连接器 **0.7.0**）：`computer` 截图改用自己的上限 `COMPUTER_SCREENSHOT_*`（默认 1568／115 万像素，与聊天图片分开），模型看到的就是来源产出的那张图；坐标可声明 `scale=1000`，越界直接报 `coordinate_out_of_range`；每步回显 `point`、`route`、`hit`，全屏截图画出指针并回显 `cursor`；新增 `zoom`、`elements`／`element`、按住修饰键的点击／拖拽／滚动、`triple_click`、`middle_click`、`key` 连按，Yuki 自己的电脑上新增 `paste`；`device_not_supported` 附事实原因 `cause`，旧连接器用到新参数时以 `connector_outdated` 拒绝而不是静默忽略。OpenAI 预设的工具截图带 `detail:"original"`。
- Computer Use (task book above, tool contract 38, local connector **0.7.0**): `computer` screenshots use their own limit `COMPUTER_SCREENSHOT_*` (1568 px / 1.15 MP by default, apart from chat images), so the model sees exactly the image its coordinates refer to; coordinates may declare `scale=1000` and out-of-range values fail as `coordinate_out_of_range`; every step echoes `point`, `route` and `hit`, full-screen shots draw the pointer and report `cursor`; new `zoom`, `elements`/`element`, clicks/drags/scrolls with held modifiers, `triple_click`, `middle_click`, `key` repeat, and `paste` on Yuki's own computer; `device_not_supported` carries a `cause`, and an older connector given new parameters is refused as `connector_outdated` instead of silently ignoring them. OpenAI presets send tool screenshots with `detail:"original"`.

## 4.0.2

4.0 的第一个正式发行，内容同 4.0.0。发布流程在各自架构的机器上分别验证 amd64 与 arm64（4.0.1 的 arm64 自检在模拟器中超时，未发布 Release）。见 [4.0.2 发布说明](docs/releases/v4.0.2.md)。

The first published 4.0 release, with the same content as 4.0.0. The release now verifies amd64 and arm64 each on its own hardware (4.0.1's emulated arm64 check timed out and was never published). See the [4.0.2 notes](docs/releases/v4.0.2.md).

## 4.0.1

4.0 的第一个正式发行，内容同 4.0.0；修正发布自检在全新部署里未生成 `character/SOUL.md` 的问题（`v4.0.0` 的发布流程因此中止，没有发布 Release）。见 [4.0.1 发布说明](docs/releases/v4.0.1.md)。

The first published 4.0 release, with the same content as 4.0.0; the release self-check now creates `character/SOUL.md` in a fresh deployment (the `v4.0.0` release stopped there and was never published). See the [4.0.1 notes](docs/releases/v4.0.1.md).

## 4.0.0

从 `v3.9.0` 到 #610 的 **146 个已合并 PR**，按功能整理在 [4.0.0 发布说明](docs/releases/v4.0.0.md)（[English](docs/releases/v4.0.0.en.md)），逐项见 [PR 目录](docs/releases/v4.0.0-prs.md)。[下载 4.0.0](https://github.com/YuanYeYouTao/Yuki/releases/tag/v4.0.0) · [升级指南](https://github.com/YuanYeYouTao/Yuki/blob/v4.0.0/docs/upgrade-4.0.0.md)。

- 一条命令安装和升级：`install.sh` / `install.ps1` 只需要 Docker 和 Compose。沙箱 Manager 进入 Compose，提供 `lite`、`headless`、`desktop` 三个档位；宿主机 systemd、loop 盘和 Squid 退出，旧部署用 `migrate-host-manager.sh` 迁移一次。
- Yuki 自己的电脑新增 `computer` 和 `browser` 工具：截屏、点击、输入和浏览器操作，`desktop` 档可在 Yuki Desktop 里观看和接管。
- 你的电脑：经本机连接器 0.6.2 和完整访问开关，在 macOS 14+ 与 Windows 上运行命令、读写文件、截屏操作（可后台操作单个窗口）、使用专用 Chrome，调用本机 Codex、Claude Code 或 ACP Agent。`copy_file` 在聊天附件、Yuki 环境和你的电脑之间复制文件。
- QQ、Telegram、飞书、Lark、个人客户端和 ACP 共用人物、记忆、工具和任务；人物与账号分开，超级管理员资格属于人物。[Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) 单独发版，管理 WebUI 退出。
- 私聊中使用工具的请求成为持久任务，插话并入原任务；每段请求和工具调用上限取消。工具精简为固定的一小组，结果直接给业务数据。
- 模型配置统一到一份 Profile，支持连接测试与按实际模型的用量查询；人格只来自 `character/SOUL.md`。
- 包和命令改名为 `yuki` / `yuki-bot`，镜像为 `ghcr.io/yuanyeyoutao/yuki`。数据库 head **0156**、Plugin API **9.0**、个人客户端 API revision **10**。

### English

**146 merged PRs** from `v3.9.0` through #610. See the [release notes](docs/releases/v4.0.0.en.md) and the [PR ledger](docs/releases/v4.0.0-prs.md); [download 4.0.0](https://github.com/YuanYeYouTao/Yuki/releases/tag/v4.0.0) and follow the [upgrade guide](https://github.com/YuanYeYouTao/Yuki/blob/v4.0.0/docs/upgrade-4.0.0.en.md).

- One-command install and upgrade: `install.sh` / `install.ps1` need only Docker and Compose. The sandbox Manager moves into Compose with `lite`, `headless` and `desktop` profiles; the host systemd units, loop disks and Squid are gone, and existing deployments migrate once with `migrate-host-manager.sh`.
- Yuki's own computer gains `computer` and `browser` tools for screenshots, clicks, typing and browser actions; with the `desktop` profile you can watch and take over in Yuki Desktop.
- Your computer: through local connector 0.6.2 and its full-access switch, Yuki runs commands, handles files, operates the screen (including one window in the background) and a dedicated Chrome on macOS 14+ and Windows, and drives local Codex, Claude Code or ACP agents. `copy_file` moves files between chat attachments, Yuki's environment and your computer.
- QQ, Telegram, Feishu, Lark, personal clients and ACP share people, memory, tools and tasks; people and accounts are separate, and superuser status belongs to the person. [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) is released separately; the management WebUI is gone.
- Tool use in a private chat becomes a durable task that absorbs follow-up messages; per-segment request and tool-call limits are gone. The tools are a smaller fixed set returning plain business data.
- Model settings live in one profile bundle with connection tests and usage by recorded model; the persona comes only from `character/SOUL.md`.
- The package and commands are `yuki` / `yuki-bot`, and the image is `ghcr.io/yuanyeyoutao/yuki`. Database head **0156**, Plugin API **9.0**, personal client API revision **10**.

## 3.9.0 - 2026-10-15

从 `v3.8.4` 到产品截点 `030917b1`（PR #437）的 **257 个已合并 PR**、逐项贡献者与升级说明见 [3.9.0 发布说明](docs/releases/v3.9.0.md)。[下载 3.9.0](https://github.com/YuanYeYouTao/Yuki/releases/tag/v3.9.0) · [升级指南](docs/upgrade-3.9.0.md)。

### 新功能与修复

- 聊天、SELF、插件、自动化和 Work 续跑共用 Main 与完整工具合同；新增手帐式管理 WebUI，可查看聊天、轨迹、用量和工作区，管理模型连接与任务路由，默认关闭。
- 会话 Compact 由当前 Main 按真实输入容量整理公共历史或私有执行尾部，支持 `/ai compact [重点]`。旧独立 Rollup 与 Work/ordinary 摘要链退役；公共检查点、原事件、私有协议、预算和已付请求沿原来源保留。
- 修复完成、等待和请求输入截断原工具批次或 Code 程序的问题。原批次先收拢，再统一结算；首次接纳与原回执原子保存，恢复不重购已付响应、不重发已确认效果，媒体仍在整批工具结果配对后交给模型。当前任务的真实取消、失败与授权撤销继续生效。
- 子 Agent 使用 Main 的完整工具能力和原根预算；真实提问可唤醒可接续的父任务，独立暂停保留。终态父任务不再产生无法兑现的等待承诺；前台可管理获准的旧子任务，无需接纳新父任务，也不复活已结束祖先。
- 统一 Conversation 公共历史，运行资料改用尖括号标记系统来源，仅用于当前激活；任务笔记保持原 Work 私有。修复 Gemini 续接、旧空摘要投影、上下文恢复与 SQLite 写事务中的准备等待。
- 简化 Memory：按需检索、按事实 ID 修改和删除，同 key 的独立事实可共存。提取、SELF 与 Dream 可独立配置；旧关系评分、自动注入、升格、容量腾位和治理队列退出。
- 当前、引用、历史、工作区和获准工具图片进入主模型原生多模态输入；新增按需读取合并转发。支持 Chat Completions、Responses、Claude Messages、Gemini GenerateContent，模型、思考、结构化输出和搜索沿显式 Profile。
- 默认 direct 镜像提供 `linux/amd64` 和 `linux/arm64`，两套安装器识别宿主架构（[PR #431](https://github.com/YuanYeYouTao/Yuki/pull/431)）。可选 Code Mode 使用独立 `codemode` 构建；持久工作环境继续单独部署。
- 清退 NapCat、MCP、Genie 语音输出、`admin_*` 聊天工具及无消费者诊断链；保留 SnowLuma、ASR、共享媒体和真实回执。默认发行采用 AGPL-3.0-only，历史资产以随包许可证为准。
- 数据库 head **0119**、Plugin API **3.5**、主 manifest **19**、Code API **`yuki.codemode.api.v2`**。从旧版升级需核对配置、插件批准和随包迁移，保全数据库、引用文件与新增回执；不能只切回旧镜像回退。

**后续计划：3.9.0 的 WebUI 是临时形态，下个大版本将以多客户端方式重构。** 历史缓存实验、缺失计量和验证范围在发布说明中分别记录，不作为新版性能或缓存命中率承诺。

### English

The release covers **257 merged PRs** from `v3.8.4` through product cutoff `030917b1` (PR #437). See the [release notes](docs/releases/v3.9.0.md) for individual contributions, [download 3.9.0](https://github.com/YuanYeYouTao/Yuki/releases/tag/v3.9.0), and follow the [upgrade guide](docs/upgrade-3.9.0.md).

- Chat, SELF, plugins, automation, and Work resumption share Main and its full tool contract. A journal-style management WebUI exposes conversations, traces, usage, workspace files, model connections, and task routes; it is disabled by default.
- Conversation compact uses the current Main model and actual input capacity for public history and private execution context, including `/ai compact [focus]`. The independent Rollup and Work/ordinary summary pipelines are retired; original events, protocol state, budgets, and paid requests retain their provenance.
- Completion, waiting, and input requests no longer truncate the original tool batch or Code program. Unified settlement follows that work; initial acceptance and its receipt commit together, recovery reuses paid responses and confirmed effects, and media follows the complete batch of paired tool results. Real cancellation, failure of the current task, and revoked authorization still stop new effects.
- Subagents share Main's complete tool capabilities and their original root budget. Real questions can wake a resumable parent without clearing an independent pause. Terminal parents no longer promise an unconsumable wait. The foreground agent can manage authorized existing children without accepting a new parent or reopening completed ancestors.
- Public history is shared by each Conversation. Angle-bracket tags identify system runtime material used only for the current activation; task notes remain private to their Work. Gemini continuation, legacy empty-summary projections, context recovery, and preparation inside SQLite write transactions are repaired.
- Memory is retrieved on demand and changed by fact ID, allowing independent facts with the same key. Extraction, SELF, and Dream can use separate profiles. Legacy relationship scores, automatic injection, promotion, eviction, and governance queues are removed.
- Current, quoted, historical, workspace, and authorized tool images use Main's native multimodal input; forwarded messages can be read on demand. Chat Completions, Responses, Claude Messages, and Gemini GenerateContent retain explicit profile choices for models, reasoning, structured output, and search.
- Default direct images provide `linux/amd64` and `linux/arm64`, with host-aware installers ([PR #431](https://github.com/YuanYeYouTao/Yuki/pull/431)). Optional Code Mode uses a separate `codemode` build; the persistent workspace remains a separate deployment.
- NapCat, MCP, Genie speech output, `admin_*` chat tools, and unused diagnostic pipelines are retired. SnowLuma, ASR, shared media, and real receipts remain. The release uses AGPL-3.0-only; historical assets retain their bundled licenses.
- Compatibility baseline: database **0119**, Plugin API **3.5**, main manifest **19**, Code API **`yuki.codemode.api.v2`**. Review configuration, plugin approvals, and bundled migrations before upgrading; preserve the database, referenced files, and new receipts. An image-only rollback is insufficient.

**Future plan: The 3.9.0 WebUI is temporary; the next major release will redesign it around multiple clients.** Historical cache experiments, missing accounting, and validation scope are reported separately; they do not promise new-version performance or cache rates.

## 3.8.4 - 2026-09-25

从正式 3.8.3 标签至发布提交的 **34 个已合并 PR**、行为边界与迁移说明见 [3.8.4 发布说明](docs/releases/v3.8.4.md)。

- Yuki 通过主 Agent 的显式 `send_message` 决定可见发言与分条发送；最终正文不再自动投递，`NO_REPLY` 可合法收尾。
- 可选的群聊语义观察、直呼名字邀请和 SELF 自主机会进入同一主 Agent；独立连续机会模型允许长时间沉寂后的偶发机会，但不保证发言。语义参与默认关闭，真实 QQ 效果仍待验证。
- SELF 自动化使用稳定主体、原群权限、统一消息发送与持久 Work 信号等待。
- 加固内部事件 ID、回执与原任务恢复；新增订阅监控并加快 GitHub Monitor 已接收队列的出队。
- 已发布镜像的数据库目标 `0072`、Plugin API 3.0；正式 3.8.3 包的数据库目标为 `0061`。

## 3.8.3 - 2026-09-20

本版完整合并 PR 清单见 [3.8.3 发布说明](docs/releases/v3.8.3.md)。

- 统一当前数据库目标为随包迁移 head 0061，移除过时发布校验常量和手写迁移清单；CI 提前检查版本与文档基线。
- 整理固定工具说明，删除失效自动化管理工具、旧目录与动态加载后备路径，退出麦当劳 MCP。

- 增加当前/引用文件读取：文件形式图片/视频、文本、PDF、DOCX、XLSX 进入完整 Main Agent；文档有界解析、截断说明与临时文件清理，不执行附件或宏，不新增独立问答上下文。

- Issue #21：支持用户发送/引用的短视频限量抽帧查看，时间位置与无音频边界随原生图片进入完整 Main Agent；包含下载、时长、分辨率和子进程超时限制。
- 视频采样按时长自适应，时长上限、间隔和最大帧数支持运行时配置；抽帧成功、失败、取消均清理临时视频与帧文件，不建立持久视频缓存。
- 视频下载预算独立调整为默认 200 MiB，普通图片仍为 20 MiB，处理后模型输入预算不变。

- DeepSeek V4.1 原生图片输入：完整 Main Agent 直接读取受控图片，表情包后台分类独立保留。
- 修复 DeepSeek Responses 忽略内置搜索后的能力误判；模型名使用 `deepseek-flash`。
- 删除联网路由器、消息域名/关键词选择与自动换后端重跑；`both` 固定提供可用搜索工具，Tavily 默认首轮常驻。旧混合模式拼写仅作配置映射，权限、预算及来源安全不变。

- 未校准的自动召回最多提供一条明确标记的词法候选，不再只能依赖全文精确匹配；纯语义候选仍不自动注入。
- 主动工具实际暴露后清除错误的 `no_memory` 原因；取消或异常退出时关闭 Memory session 并标记未完成判定。
- 自省修复提示明确按真实证据拆分超限片段，不放宽引用上限或丢弃证据。
- 部署核对旧环境提取等待窗口与合并输出预算，分别恢复至 3600 秒和至少 4096 tokens。

## 3.8.2 - Release candidate

### Memory reliability and evidence-seeking

- Canonical Conversation 决定自省配置范围，不再把 Yuki Presence 当作 Person。
- 自省逐片段绑定真实来源；Dream 使用有界定向修复、绝对长度预算和失败公平调度。
- 自动召回跨目标统一排序，主题优先；主动读取保留意图、严格日期与有界结果语义。
- Main Agent 使用固定查证合同，工具可见性、查询、实际暴露和使用判定分开观测。
- 全部生成任务至少 low 思考；修复 runtime settings 派生缓存及工具结果 grounding 丢失。
- 修复 SELF 工具证据版本继承、证据文本审计误报与 Dream 回滚跨事实软引用防护。
- 历史迁移丢失的状态链/证据仅完成隔离恢复演练；升级不会自动导入旧备份。
- 不宣称消除幻觉或达到独立真实相关性指标；详见 3.8.2 发布说明中的限制。

### Memory worker recovery

- 自省调度循环隔离意外异常，批次失败按持久化结果恢复，避免单次异常留下永久 processing
  并停止后续周期；已结束的调度任务可以重新启动，错误日志不携带记忆正文。
- Dream 默认请求预算增至 24，保留每轮 12 个 cluster。预算耗尽前尚未执行的工作记为
  `budget_deferred` 并留待后续增量规划，不再冒充执行失败。

### Memory P1 governance

- 普通自动提取按 canonical owner 聚合到 12 条、8,000 字符或一小时；失败重试和过期 lease
  仍立即恢复。自动首次写入要求显式价值字段并只保留稳定事实、持续偏好及有意义的一次性经历。
- 结构化读取统一使用历史共同群关系，列表、搜索、详情与主动工具共享同一后端 Scope Resolver；
  写入、evidence、private SELF 与插件身份边界不随读取扩权。
- `0051` 增加无正文 recall attribution 与主动读取结果观测，区分零注入、未评估、失败和已评估
  未使用。质量数据集升级为 v2；微基准延迟需同时超过 25% 与 20ms 才判定回归，其他质量门不变。

### Plugin wakeup causality and stable Main Agent context

- 插件 `external_event` 继续独立落账；需要主动点评时只创建可靠 WakeupRequest，并唤醒与普通聊天
  完全相同的 Main Agent 生成路径。Conversation snapshot、Rollup、raw history、Memory、工具
  schema、模型 profile、reasoning 与输出限制不因 `PLUGIN_BACKGROUND` 改变，当前事件只作为不
  落账的最后一条临时 user input。
- 删除 external 专用 composer/context/generator、tool-free/read-only Agent、伪工具对齐和插件专属
  模型循环限制。没有真实用户事件证明的 mutation/admin 能力继续失败关闭，canonical target
  允许的 Web、Memory read 与 history read 保持可用。
- Alembic `0050` 为 `chat_events` 增加可空自引用 `caused_by_event_id`。插件主动回复以真实 outbound
  message 保存；模型历史和 Rollup source projection 使用有界因果标签，平台正文不变。
- pending/processing 唤醒任务持有 Rollup coverage fence，阻止来源事件在生成完成前被覆盖；终态
  自动释放。Provider 诊断新增实际归一化请求的无正文 instructions/tools/input-prefix/cache-shape
  哈希，用于确认插件唤醒不会主动制造早期缓存分叉。

## 3.8.1 - 2026-08-27

### External event isolation

- Plugin background notifications are stored as canonical `external_event` rows instead of ordinary
  `system` conversation messages. They no longer enter normal history, impersonate a speaker, or split the
  stable provider prefix.
- The main Agent sees only a bounded, explicitly untrusted recent-event digest. External rows have zero
  foreground Prompt cost, while durable watermarks and compaction source accounting retain continuous raw
  coverage.
- Background turns, replies, tools, Memory, Automation and delivery side effects now revalidate immutable
  conversation, authorization and notification snapshots immediately before use.
- Notification idempotency covers the full Host request, including text, payload, target, Agent intent and
  ordered media identity. Conflicting reuse fails closed.

### GitHub Monitor

- Repository events use a CAS-backed oldest-first WAL with durable accepted/committed cursors, payload
  fingerprints, target snapshots, crash recovery, explicit gap state and byte-stable retry requests.
- Adjacent Create/Delete and Watch/Fork events can be coalesced inside the plugin. Push, Release, PR, Issue,
  comments and reviews remain singletons; aggregate cards are intentionally disabled.
- Batch keys derive from ordered singleton keys, payloads retain every source event ID under the Host 32 KiB
  limit, and `coalesce=false` safely drains unsealed work as singletons.

### Operations

- Product version is 3.8.1; Alembic remains `0049` and Plugin API remains `2.0`.
- Existing 3.8.0 deployments must stop writers, snapshot DB/WAL/SHM and run the offline conversation
  uncovered recount before the 3.8.1 Bot resumes writes.
- Installers and the manual upgrade path now stage built-in plugin code, run a read-only recount check,
  import legacy GitHub queue state under an exclusive transaction, and fail closed before Bot startup.

## 3.8.0 - 2026-08-26

### Canonical-only identity

- 一个数据库对应一个永久 Yuki；Person、IdentityBinding、Space、SpaceBinding、Presence 与
  canonical Conversation 成为唯一运行身份模型。
- 私聊按 Person、群聊按 Space 聚合；关系、Memory、偏好、自动化与插件状态不再绑定 Yuki QQ
  或 Gateway Provider。
- 删除 v1、dual-write、identity backfill/cutover、3.6 配置迁移与旧 carrier 运行路径。
- NapCat 与 SnowLuma 同为正式 Provider；不同 QQ 可并存，同一 QQ 的第二条活动连接失败关闭。

### Database

- Alembic `0048` 重置为无父 revision 的冻结 canonical baseline，fresh database 直接创建最终
  canonical schema。
- `0049` 只桥接已经完成 canonical v2 的历史 0048；v1、conflict、processing lease、ownership
  缺口或 schema manifest 不匹配均失败关闭。
- `0049` 原子删除 legacy carrier 和迁移状态，不提供 downgrade；回退只能恢复同一时点
  DB/WAL/SHM 快照。

### Conversation / Memory fixes

- OneBot `original_message` 成为正文、附件和 mention 顺序的唯一来源；单/多/重复 @、引用、
  mention-only 与历史 segments 共享 MentionProjection，修复 Issue #50。
- PERSON、PERSON_GROUP、GROUP 的 `memory_change` 忽略合法但无意义的 SELF visibility hint，
  不再产生 `visibility_only_valid_for_self_memory`；SELF 安全规则保持不变。
- canonical Conversation、Rollup、Memory partition、Relationship 与 forget 行为不再经过
  runtime epoch 或旧 ORM 分支。

### Control Plane / Provider / release

- transport-neutral Control Plane 继续作为未来 WebUI 的唯一业务后端边界；本版不增加管理
  HTTP API、登录或前端。
- SnowLuma noVNC/WebUI bind address 可配置且默认 `127.0.0.1`；公网绑定必须由部署方提供强密码、
  防火墙和可信来源限制。
- 安装器默认版本改为 3.8.0；README、升级、Provider、架构与 Release 文档收口到 head 0049。

## 3.7.1 - 2026-08-21

### Conversation Scope / Rollup

- 水位、未覆盖计数和热尾切分改用 Prompt `main_agent_history` 尺子，与前台渲染同源；
  压缩模型输入仍走 `rollup_source_projection`。
- 文档写清 256 条热尾 floor 优先于 20480 字符 target；最终前台检查仍用 admit。
- `CONVERSATION_ROLLUP_LLM_ORIGINS` 真正生效：白名单外或混合 batch 直接 extractive。
  自主出站打标 `autonomous_group`。

### Memory / Vision

- 群观察轮次不再入队 Memory V2；被 @ / 会回复的轮次仍抽取。
- Turn Vision 成功后为单图写入 `meme` 缓存别名，表情分类可复用，避免同一张图再打一路。

### Conversation Runtime

- 自主参与门槛默认改为 `80`。`0` 几乎总会插话。

## 3.7.0 - 2026-08-20

### Conversation Scope / Rollup

- 群聊短期会话统一为 Bot + 群；单检查点 Rollup 与 Alembic `0042`。详见
  [3.7.0 发布说明](docs/releases/v3.7.0.md)。
- Rollup 源投影按默认时区（`Asia/Shanghai`）渲染库存 UTC，避免模型把 11:21Z 读成上午。
- 模型出口剥掉行首 `>` 引用前缀，避免 QQ 打出引用块标记；Prompt 历史不再剥这层前缀，以免打断 DeepSeek 公共前缀。
- 插件后台轮次声明与群聊相同的首轮 `tools[]`，真实调用仍关闭，避免 0/3 工具把缓存前缀切断。

## 3.6.2

### Conversation History

- 近窗左沿只认落库 `coverage_end`，超预算时同步 extractive，不再按高低水位从尾巴滑动重切。
  历史合同见 [conversation-rollup.md](docs/history/2026-08/conversation-rollup.md)；施工任务书已在
  3.8 canonical-only 收口时移除。
- 热尾改为条数帽与渲染字符帽的交集；短消息不再把整段未覆盖原文护住。
- 有覆盖后仍可继续切 extractive。`raw_history_window_shifted` 仅在本 turn `coverage_end` 前进时为真。
- 默认热尾 `32` 条 / `1600` 渲染字符，近窗预算比 `0.40`；同一 assemble 最多同步 extractive `3` 刀。
  这些键可运营，不写死在运行时分类器里。
- 无需新 Alembic。当时的独立升级指南已在 3.8 canonical-only 收口时移除。

## 3.6.1 - 2026-08-19

### Conversation History Rollup

- 长会话在有 extractive / active 覆盖后缩短原文近窗，把较早历史编译成第二条 SESSION system。
  `chat_events` 仍是唯一原文；摘要不进入 Memory V2。
- 切窗当下只写零 LLM 的 extractive；后台 `ModelTask.CONVERSATION_COMPACTION`（默认 Flash）把同一
  `source_fingerprint` 升级为结构化摘要。没有覆盖时禁止切窗。
- `PromptCompiler.compile` 为三路：STATIC → SESSION → history → current+TURN。SESSION 先占
  历史字符余额，再选近窗。static 前缀不含 rollup。
- 新增 `get_chat_history_around`；缩短近窗后可按 `#event_id` 回读被覆盖原文。
- Alembic `0041` 增加四张 `conversation_history_*` 表，不改写原始事件与 Memory V2。
- 运维命令：`qq-ai-bot-cli history-rollup status|inspect|rebuild|invalidate|reconcile`。
  默认脱敏，不含正文。
- L0 成员按 `event_id` 排序。时间乱序事件不再让聊天轮因 `FrontierInvariantError` 失败；
  覆盖失败时退回原文近窗。

### 升级与观测

- 历史行为见 [3.6.1 发布说明](docs/releases/v3.6.1.md)。独立升级指南和施工期性能报告已在
  3.8 canonical-only 收口时移除；未实测数据不外推。

## 3.6.0 - 2026-08-18

### Conversation / Memory / Capability Runtime

- 删除强制 Planner 与 Flash Tool Selection。普通文本进入 Main Agent 前不再有生成式路由请求。
- 私聊、@、回复机器人直接准入，不再计 necessity 分；群聊自主参与只做本地评分，默认只读。
- Plugin API 2.0 生效。`planner.signal.register` 批准在 `0038` 被撤销，须按
  `admission.signal.register` 重新批准。
- `model_profiles` schema v3 与 `qq-ai-bot-cli setup migrate-3-6` 成为 3.5.3 升级的前置步骤。
- Alembic `0040` 删除 `planner_runs` 并改写剩余 Planner 覆盖；downgrade 显式拒绝。
- 安装器在迁移前快照 SQLite 与 WAL/SHM；备份或校验失败不得启动 migrate-3-6。

### 升级与观测

- 历史行为见 [3.6.0 发布说明](docs/releases/v3.6.0.md)。独立升级指南和施工期性能报告已在
  3.8 canonical-only 收口时移除。

## 3.5.3 - 2026-08-16

### Guided Deployment v1

- 新增彩色交互式 `qq-ai-bot-cli setup`，在构造完整 Settings 前即可从空部署目录配置管理员、
  主模型及 Flash、Embedding、Web、Vision、MCP、Plugin、Automation、Speech 八类可选能力。
- 向导按选择条件提问，隐藏所有密钥输入，以脱敏摘要确认后原子写入；重跑时支持区块级修改、
  未知 `.env` 项保留、配置备份轮换和取消零写入。
- 模型档案由向导显式生成：Flash 关闭时全部任务使用主模型，开启时结构化后台任务使用 Flash；
  DeepSeek Responses 保留原生 Web 能力且请求继续完全省略 `tool_choice`。
- MCP 引导仅接受 Streamable HTTP，并把敏感 Header 移入 `.env`；插件只扫描 Manifest，逐项批准
  后在数据库迁移完成后应用，不导入插件代码，也不自动启用任何插件。
- 新增 Linux 与 Windows 安装器，校验精确版本部署包后用一次性无 Docker Socket 容器运行向导，
  再固定执行 Compose 校验、拉取、启动、插件应用和健康检查。
- Release 资产新增 `install.sh`、`install.ps1` 和 `SHA256SUMS`，生产 Compose 增加只读
  `.mcp.json` 挂载；正式平台仍为 `linux/amd64`，Alembic head 保持 `0036`，Plugin API 保持 `1.1`。

## 3.5.2 - 2026-08-15

### Versioned Docker Release

- 正式发布 `linux/amd64` Bot 与 Genie-TTS Worker GHCR 镜像；两个镜像共享 Yuki `3.5.2`
  标签和 OCI release metadata，Worker 内部组件版本保持 `1.9.0`。
- 根 Compose 改用固定版本镜像并移除生产构建；新增开发 Compose 覆盖，源码开发仍可构建本地
  `dev` 镜像。
- Release workflow 校验 Tag、包版本、运行时版本、锁文件与 Memory Release Check，复用完整质量
  门禁，并在推送不可变镜像前执行无源码 Smoke 与持久化检查。
- GitHub Release 附带白名单生成的部署压缩包、生产 Compose、环境模板和升级说明；普通用户无需
  安装 Python、uv 或克隆源码即可部署。

## 3.5.1 - 2026-08-15

### 自适应记忆生命周期

- Planner 在单次规划中输出结构化记忆访问方式、目的、主体、实体、时间和类型提示；后端保持
  人物、群和 SELF 可见性硬边界，并在 FTS/Semantic、RRF 之后按意图和 Activation 重排。
- 新增按记忆类型指数衰减的 Activation、Recall Receipt、发送后使用归因和 CAS 强化；归因由
  可抢占的后台 Flash Worker 完成，不再要求主 Agent 自报，也不阻塞正文发送。
- Alembic `0035` 增加 Activation 与 Recall Receipt，`0036` 将旧归因配置键迁移到异步归因开关；
  Plugin Memory Facade 和管理搜索继续保持纯读取与既有合同。

### 召回与写入隔离

- 自动召回、显式记忆工具读取和记忆修改形成互斥路径；自动召回按 purpose 使用全局 3/4/6/8
  条上限，并保留每目标 4 条上限，减少上下文和重复工具调用。
- 记忆创建、纠正、撤回和恢复只开放 `memory/write_state` 能力；最终回复由真实 mutation receipt
  完成门约束，未提交、歧义或未找到时不能声称成功。
- DeepSeek Chat Completions 与 Responses 请求均省略不受支持的 `tool_choice`；mutation 写能力
  不受通用候选工具裁剪，用户可见标签只能返回有界候选，不能触发模糊写入。

### 验证

- Ruff、mypy、1111 项 pytest 与 Memory Quality 18/18 cases、38/38 gates 通过；唯一跳过项为
  需要显式凭据的真实 Qwen Embedding 在线测试。
- 生产小批测试完成创建、自动读取、显式工具读取、纠正、撤回和重复撤回；事实版本链、mutation
  receipt、数据库完整性、Bot 健康状态和 OneBot 连接均通过核验。

## 3.4.5 - 2026-08-08

### Memory V2 写入质量与自主反思

- 自动记忆增加确定性的主体归属与长期价值策略；不确定事实先进入 7 天隔离候选区，普通人物
  候选需要两条独立可信证据才能晋升，Yuki 自我候选只交给独立 Self Reflection 处理。
- 新增每天 `04:00、12:00、20:00` 的 Yuki 自省 Worker，通过真实聊天事件、已投递回复和可信
  工具回执自主新增、纠正、合并、争议或失效动态 SELF 记忆，并保护身份、核心、安全和权限键。
- 事实增加验证版本、最近审计时间与 `legacy_unreviewed / verified / quarantined` 状态；提供分离的
  用户记忆与 SELF 记忆内部 dry-run 审计服务，不执行全库扫描。

### Planner 工具路由与成本

- Planner scope 描述改为具体能力摘要；明确工具任务选择最小 scope，并用规范化 intent 帮助本地
  工具匹配。Core 工具补充中文同义搜索标签和首轮命中指标。
- 首批 inherited 工具仍限制为 6 个，`request_tools` 保留为真实后端权限内的漏召回保险。
- 主 Agent 默认历史预算收紧为 12000 字符，每轮最多 8 次工具调用、6 次模型请求，单个工具结果
  最多 8000 字符；重复无进展工具批次会提前停止并进入最终回答。

### 主 Agent 会话身份

- 主 Agent 历史使用稳定的 `EventRecord.id` 作为消息引用，同一群名片与 QQ 的连续发言合并为
  一个身份信封；正文保持原样，Planner、自省和审计继续使用各自既有投影。
- 输出清理器同步移除模型误复述的新身份信封、事件号以及 reply/mention 元数据，避免内部上下文
  标记泄漏到 QQ 消息，同时保留普通句子中出现的相似文本。

### 兼容性

- Alembic `0030` 非破坏性增加记忆质量、候选、自省状态与有界工具回执结构。
- Plugin API 保持 `1.1`。本版本已完成正式发布验证，升级前仍建议备份 `data/`。

## 3.4.4 - 2026-08-06

### Prompt 缓存稳定性

- 主 Prompt 将历史消息放在动态运行时上下文之前，并把当前触发消息作为独立末尾输入，减少
  动态字段变化造成的前缀缓存失效。
- 历史窗口采用可配置的高低水位分块滚动，在达到上限前保持相同起点，避免每轮删除最旧消息
  导致历史前缀持续变化。
- 首批 Core/MCP 工具和 Schema 使用宽松默认预算，遗漏能力仍可由 Agent 按需加载；最终工具
  定义、Flash 候选目录与请求结果按规范名称稳定排序。
- 默认推理深度由 `max` 调整为 `high`，保留显式切换到 `max` 的能力。

### 输出清理

- 输出清理器兼容省略 `消息` 或 `时间` 字段的发送者身份头，避免模型复述的
  `[发送者:...|QQ:...]` 内部元数据泄漏到 QQ 回复。
- 新增缩短身份头和正文同行场景的回归测试。

## 3.4.3 - 2026-08-06

### 会话事件身份快照

- `chat_events` 直接保存消息到达时的发送者昵称与当前群名片，不再在 Prompt 装配阶段从人物
  目录反查历史发言人。
- 每条历史消息向 Agent 自包含投影发送者显示名、QQ、消息 ID 和回复目标，普通聊天、
  插件后台会话、兼容历史视图与历史搜索共用事件内的身份事实。
- 删除独立的相关人物上下文及其数量配置；明确提及和回复对象的记忆检索改用独立的
  `memory.max_referenced_targets` 限制。
- Alembic `0029` 以空快照兼容已有事件，新写入事件开始保留 OneBot 提供的原始身份字段。

### Prompt 与 Planner 可靠性

- Prompt 不再携带逐条时间字段，降低短期上下文 Token 开销；统一输出清理器会剥离模型复述的
  新旧内部身份头，已落库的污染文本也不会继续进入后续历史。
- Planner 的 `messages` 只包含当前消息之前的历史，当前触发消息只保留在
  `current_message`，修复将单次发言误判为重复发送的问题。
- 生产数据库发布门禁同步要求 Alembic `0029`，与当前迁移头保持一致。
- README 架构概览改为端到端 Mermaid 流程图，覆盖 OneBot 入站、Planner、Memory V2、统一
  工具内核、自动化、插件后台、联网、多模态、输出效果与持久回执。

## 3.4.2 - 2026-08-05

### GitHub Release 卡片

- GitHub Monitor 为 `ReleaseEvent` 增加与 Push 相同视觉体系的 1200×630 暗色 PNG 卡片。
- 卡片展示仓库、发布者、版本标签、正式版/预发布/草稿状态、目标分支、附件数量与有界发布说明。
- 事件归一化补充 Release 卡片所需的安全字段，并通过统一卡片分发入口复用现有媒体 Outbox。
- 新增长中文、长说明、事件归一化与通知媒体投递测试；插件版本提升至 `1.1.0`。
- 本版本不新增数据库迁移，Alembic head 仍为 `0028`。

## 3.4.1 - 2026-08-05

### GitHub Monitor 与 Plugin API 1.1

- 新增多仓库 GitHub Monitor，可向多个 QQ 群或私聊发送中文事件、Push PNG 卡片和可选
  Yuki 自然点评；支持首次基线、事件过滤、稳定去重、条件请求与 Rate Limit 退避。
- Plugin API 扩展为 `1.1`，新增后台服务、媒体制品、持久通知、目标授权、受控 Agent 点评和
  Host HTTP Secret credential 注入。
- Alembic `0028` 非破坏性增加外部事件字段、通知 Outbox、媒体制品和后台点评任务；原有
  聊天、记忆、关系、自动化和插件数据保持不变。
- 插件配置序列化支持 Pydantic Model、`set` 与 `frozenset`，修复添加仓库时的 `TypeError`；
  插件启动失败也不再错误回复“已启用”。
- 重新设计 GitHub Push 卡片，并在 Bot 镜像安装轻量中文字体，修复 Linux 容器中文方框乱码。
- 版本提升至 `3.4.1`，完整说明见 `plugins/github-monitor/README.md` 和
  `docs/releases/v3.4.1.md`。

## 3.2.0 - 2026-08-03

### Yuki 自我长期记忆

- Memory V2 新增 `self` 作用域和 `current_self` 检索目标，用于保存 Yuki 自己形成的事实、
  偏好、经历、反思和原则；静态核心人格与系统规则仍保持更高优先级。
- Planner 新增默认关闭的 `self_recall`，只有问题明确涉及 Yuki 自己的过去、偏好、观点变化或
  自我认识时，才构造 SELF 目标并复用现有 FTS、Embedding、混合 RRF 和上下文预算。
- SELF 事实按 `global`、`private`、`group` 可见范围在候选查询前硬过滤，避免跨私聊或跨群泄露；
  Alembic `0027` 非破坏性增加可见范围字段、约束和唯一 active slot 索引。
- 统一 `memory_change` 支持 Yuki 自主创建、纠正、撤销、恢复、争议和合并自我记忆，要求当前
  真实入站消息证据，并拒绝 identity、core、safety、system、permission 和 runtime 保护键。
- 新增只读 `get_self_memories`，支持相关检索和总览，只返回当前会话可见的 SELF 事实投影，
  不暴露可见用户/群 ID、原始证据身份或审计内部信息。

### 工具链可靠性

- 允许绑定当前真实群消息的自主回应调用 `memory_change`，定时任务、系统任务和无真实事件的
  后台流程仍不可调用。
- 自动化意图检测改为按句判断，避免把一处“今天”和另一句“告诉我”拼成不存在的定时任务，
  从而错误覆盖 Planner 的 memory 工具域。
- SELF category 白名单成为统一领域契约，并同时暴露在工具 Schema 和拒绝回执中，使 Yuki 能
  使用 `self_fact`、`self_preference`、`self_episode`、`self_reflection`、`self_principle`
  正确提交或自行纠错。

### 发布

- 版本提升至 `3.2.0`；Plugin API 仍为 `1.0`，Alembic head 为 `0027`。

## 3.1.0 - 2026-08-03

### Memory Mutation V2

- 新增主 Agent 唯一记忆写工具 `memory_change`，支持 create、correct、invalidate、restore、
  contest、merge、reassign 和 update_metadata，并以实际 applied operation/outcome 驱动回复。
- 新增统一 `MemoryMutationService` 与 Alembic `0025` mutation receipt；Agent 与 Worker 通过
  request/claim 双指纹去重，事实、证据、状态和回执原子提交。
- 新增 Alembic `0026` 可恢复反思任务；有界扫描重复、争议和 `person_group` 归属异常，支持
  持久领取、指数退避、进程中断恢复，并只经统一变更服务执行合并或争议标记。
- 生产 Memory Worker、确定性记忆/偏好命令、管理员 Action、Plugin Memory Facade 和有界
  lifecycle reflection 接入统一变更边界；普通成员可影响本人、当前群及群内人物记忆，同时
  保留 `third_party` 来源。
- 群友读取以当前群 `person_group` 为基础，并只读投影由目标本人在当前群 evidence 支持的
  `person`；不暴露 evidence、其他群事实或变更权限。

### Host 管理的插件直达绑定

- 新增启动期静态 `PLUGIN_DIRECT_COMMAND_BINDINGS`，把受审阅前缀绑定到已批准、已启用、运行中的 `USER` 插件命令；拒绝空白、控制字符、斜杠、AI 前缀和任意互相重叠的前缀。
- 直达匹配只新增明确触发信号；群/私聊准入、持久消息去重、入站账本、命令限流、图片写隔离、插件权限、真实调用上下文和超时保持不变。
- configured-but-inactive 绑定失败关闭且不进入 Planner，插件 doctor 输出 active/inactive 原因。
- 确定性插件直达命令不再进入自动 Memory Worker，避免把 `*签到` 等游戏语法误抽取为长期记忆。

### Plugin API 与养鲲游戏

- `CurrentMessage` 新增默认空元组的可信 `mentioned_user_ids`，按真实消息顺序去重并剔除机器人自身；Feature Registry 新增 `message.current.mentions.v1`。
- 内置 `io.github.yuanyeyoutao.kun-game`，完整覆盖养成、PVP、BOSS、拍卖、小游戏和 SUPERUSER 管理动作；`*` 只绑定普通 `play`，管理动作仅保留长入口。
- 游戏规则为无 I/O 的确定性引擎，使用上海消息时间与局部 RNG；状态按群/私聊隔离，以每作用域锁和完整状态 CAS 一次提交。
- 修复负数和非有限数、重复处罚、属性重复显示、数星星答案、BOSS 排行、拍卖买方覆盖和文本 QQ 目标问题；不提供旧 AstrBot JSON 运行时迁移。
- 版本提升至 `3.1.0`；Plugin API 仍为 `1.0`，养鲲功能本身不新增迁移；当前开发分支的
  Alembic head 为 Memory Mutation V2 的 `0026`。

## 3.0.3 - 2026-08-02

### 日常表情节奏

- 新增可热修改的 `emoji.spontaneous_frequency`，默认 `0.15`；Yuki 可通过现有管理员配置工具按自然语言修改全局、群或用户作用域的日常表情频率。
- Planner 复用本轮已有的近期账本读取统计真实表情投递比例，连续分段消息按一次回复计算；超过目标频率时后端禁止日常 `optional`，明确索要表情的确定性发送路径保持不变。
- 不新增模型调用、数据库查询或迁移；现有同表情冷却、作用域冷却和候选选择规则继续生效。

### 设计文档与项目资源

- 新增 `memory_change` 自主记忆更改接口讨论稿，覆盖普通用户委托、Yuki 自主纠错、版本化变更、权限范围和跨入口幂等设计；本版本只提供设计文档，不改变运行时记忆行为。
- 新增 `img/Yuki_avatar.png` 项目头像资源。
- 版本提升至 `3.0.3`；不新增 Alembic 迁移，不清理或改写既有数据，head 仍为 `0024`。

## 3.0.2 - 2026-08-02

### Planner 响应瘦身

- 新增模型专用的稀疏 Planner 输出边界：发送方式、记忆深度、表情和语音保留明确决策，
  `intent`、目标人物、引用消息、等待时间、效果细节等次要字段省略时由后端补充默认值。
- 稀疏输出会转换回严格的 `TurnPlan`，不会将可空字段扩散到 Agent、工具内核或回复发送层；
  工具选择省略时保持原有 `inherit` 行为，避免静默关闭联网、记忆和 MCP 能力。
- 使用当前 DeepSeek Flash 配置进行真实调用验证，代表性 Planner 输出由旧版平均约 403 tokens
  降至约 222–227 tokens；联网意图仍能保留对应工具 scope。

### README 首页

- 更新 README 首页排版、功能概览、技术栈、快速开始和文档导航，并补充 MIT License。
- 在项目大标题上方居中展示 Yuki 形象图。

### 群聊表情可靠性

- 修复群聊表情作用域查询复用同一 SQLAlchemy 实体导致的 auto-correlation 异常；外层启用
  作用域与群禁用覆盖现在使用独立 alias，群 A 的禁用不会影响群 B 或私聊。
- 表情准备改为 `ready / no_candidate / repository_unavailable / asset_missing /
  storage_missing / unexpected_failure` 强类型结果；可选表情故障不再终止正常文字回复。
- 明确索要表情的独立消息由 PlannerService 生成确定性 `emoji_only` 计划，不调用 Planner LLM、
  Chat Agent 或工具；Planner 超时降级不再继承工具范围，最多只做一次无工具正文请求。

### 真实发送回执与故障恢复

- `OutboundSender` 统一返回带真实平台消息 ID 的 `OutboundSendReceipt`；OneBot 缺失或无法识别
  消息 ID 时视为发送失败，删除已确认发送链路中的本地假 UUID。
- 回复序列可只恢复失败的媒体效果：optional 静默跳过，preferred 与 emoji-only 使用确定性短文字，
  不重试原图、不换图，也不重新调用 Planner、Agent 或视觉模型。
- 平台已接收后，即使账本或表情使用记录写入失败也不会重发；发送、账本与使用记录分别记录状态。
- 新增可信 `recent_delivery`，只向下一轮投影当前精确会话最近三条已确认消息的 ID、时间、文本
  存在性和媒体种类，不包含表情 ID、图片描述或媒体字节。

### 后台任务与验证

- 自主群聊 detached task 增加 owner/done callback，统一消费异常、清理 task 引用并统计失败，
  消除 `Task exception was never retrieved`。
- 新增真实 SQLite 群作用域、表情准备、OneBot 回执、回复恢复、Planner 快路径、近期投递与
  自主任务回归测试。
- 版本提升至 `3.0.2`；不新增 Alembic 迁移，不清理或改写既有数据，head 仍为 `0024`。

## 3.0.1 - 2026-08-01

### DeepSeek V4 Flash Max

- 主聊天模型改用 DeepSeek 官方滚动别名 `deepseek-v4-flash`，保持 Planner 等结构化辅助任务的
  独立 Flash 非思考路由不变。
- 新增 `LLM_REASONING_EFFORT=high|max`，在思考模式开启时向兼容接口发送
  `reasoning_effort`；当前本地部署使用 `max`。

### Planner 按需记忆检索

- 新增 `none / lexical / hybrid / overview` 四级记忆上下文计划：纯效果回复不装配聊天上下文，
  简短日常交流优先使用本地词法检索，只有人物事实、偏好、模糊指代和历史语义问题才调用
  Embedding，显式记忆概览继续走不生成查询向量的概览模式。
- Planner 只选择检索深度，人物、QQ群和会话范围仍由后端根据真实事件确定；语义检索未配置或
  临时失败时自动降级为词法检索，不影响正常回复。
- 增加有界的进程内 query embedding 缓存，默认保留 10 分钟、最多 512 项；缓存键使用查询与
  profile 的哈希，不持久化原始查询，并合并并发的相同请求。
- Planner 日志与事件增加记忆模式和原因码，补充纯表情零上下文、分级检索、语义降级和缓存命中
  回归测试。

### 回复节奏调整

- 日常分段消息之间采用 1–2 秒随机间隔，避免连续多条消息瞬间刷出，同时不恢复旧版 3–5 秒的
  较长停顿；该等待仅发生在同一回复序列的第二条及后续消息之前。
- 保留新消息取消旧回复、网络超时、失败重试和限流；这些属于正确性与稳定性机制，不是拟人化发送延迟。

### Planner 执行边界修复

- 表情回复改为由 `TurnPlan.emoji` 独占规划和发送；`emoji_only` 会关闭本轮工具范围并直接进入
  回复效果发送层，不再额外调用 Chat Agent，也不再把 `send_emoji` 暴露成一套重复决策工具。
- 回复完成条件由“正文不能为空”改为“至少存在一个可见输出”；Planner 已安排的表情可以独立
  完成本轮，普通文字轮与需要正文合成的语音轮仍保留空响应重试和安全降级。
- `request_tools` 继续支持 Agent 按需加载被 Schema 预算省略的工具，但候选目录严格限制在
  Planner 本轮已批准的 scope 内，不能从用户的完整理论权限目录跨 scope 扩张。
- 增加 Planner 表情可用性、独占效果规范化和动态工具越界回归测试；自动化与插件的独立表情
  发送接口保持不变。

### 表情选择延迟优化

- 日常可选表情直接采用本地描述、标签、OCR、使用场景和冷却规则的评分第一名，不再同步调用
  Qwen 视觉模型。
- 用户明确索要表情时，只有前两名本地分差不超过 `0.75` 才进行视觉精选；候选数量从 6 降为
  3，视觉精选最长等待 2 秒，超时、失败或返回非法编号立即回退本地第一名。
- 新表情入库仍由后台 Qwen 视觉分类生成描述、情绪标签、适用场景和置信度，不影响当前聊天
  回复速度。

### 文档与发布

- 使用精简版项目介绍作为根目录 README，将原完整部署、配置、命令和架构说明迁移到
  `docs/help.md`，并修复迁移后的全部相对链接。
- 版本提升至 `3.0.1`；本补丁不新增 Alembic 迁移，不清理或改写现有聊天、记忆和表情数据。

## 3.0.0 - 2026-08-01

### Memory V2 正式质量门禁

- 新增 `memory/quality/` 独立质量包和 18 个版本化合成案例，使用真实 Memory V2 写入、FTS、
  Fake Embedding 语义检索与上下文服务，输出严格结构化指标及 JSON/Markdown/JUnit 报告。
- 新增外部 `memory_quality_gates.toml`、冻结 baseline 和独立 GitHub Actions job；无分母指标保持
  `null`，CI 不调用真实模型/Qwen，不读取真实聊天数据，也不会自动降低阈值或重写 expected。
- 新增显式合成大库性能场景：100 用户、10,000 facts、10 个群、100,000 条事件，测量 rebuild
  plan、keyset、混合检索、上下文投影、峰值内存和请求计数；结果按机器类别写入 baseline，
  不读取生产数据库，也不把跨硬件绝对延迟作为 CI 门禁。
- 新增 `memory quality validate-dataset|run|compare|update-baseline`、契约目录与 Plugin API 1.0
  快照；Memory Fact/Evidence v2、Query/Context/Embedding/Rebuild/Quality/Performance 公共契约正式冻结。
- 当前合成数据集 hash 为
  `6d2711f8d3882fefcbca82a39a073fd5f8e3c22cd26ffb36f89353170b0a3f15`，门禁配置 hash 为
  `281e6f2013b93569fc059a285097b4bff4ce305f40109af89db7be7764fe6120`；18/18 case、
  38/38 绝对门禁通过，最终回归为 722 passed、1 skipped。

### 生产治理与发布收口

- 新增必须显式指定数据库的内容无关 `memory audit`、fingerprint 保护的
  `memory hygiene scan/apply` 和只读 `memory release-check`。Hygiene 只处理来源明确无效的自动
  事实与可重建派生数据，不自动改 explicit/contested 事实，不物理删除事实或证据。
- 新增 fresh、2.1.2、a1、a2、b1、b2、rc1 到 `0024` 的迁移矩阵；正式版没有新增生产迁移，
  不自动 rebuild，不恢复 Memory V1，Plugin API 仍为 `1.0`。
- 版本提升为 `3.0.0`，补齐指标分母、运维、升级、隐私、故障排查与正式发布报告。

## 3.0.0rc1 - 2026-08-01

### 从事件账本受控重建

- 新增显式 `plan → start → review → approve/reject → commit` 历史重建流程，只读取固定快照内的
  `chat_events`。plan 不调用模型，提取阶段只暂存 proposal；升级、启动和 Worker 启动均不会
  自动创建、开始或恢复任务，进程重启会把执行中任务持久暂停。
- 实时记忆与历史重建共用 `MemoryEventExtractor`、`MemoryClaimProcessor`、`SubjectResolver`、
  Claim Validator、冲突候选和 `MemoryFactService`。空消息不提取，证据必须逐字来自当前事件，
  上下文只按 `current_speaker / other_member / bot` 辅助消歧，交互偏好不再混入人物事实。
- 历史提交会重新加载和校验源事件、身份与 live receipt；旧事实不能覆盖较新的 active 事实，
  相同历史证据不会把 `last_confirmed_at` 改早，过期事实只能跳过或保存为 invalidated，容量已满
  时不会淘汰当前事实。

### 持久状态、管理与运维

- 非破坏性 Alembic `0024` 新增 `memory_rebuild_runs/items/proposals`，并扩展
  `memory_jobs` 为 live/rebuild 共用的逐事件 receipt。扫描采用 `occurred_at + event_id` keyset，
  支持配置化提取并发、持久退避重试、暂停、恢复、取消、审阅分页和暂存清理；run 同时持久
  累计真实模型请求、供应商 usage token 与延迟统计。
- 新增 `/ai memory rebuild ...` 超级管理员命令和十个同服务 Tool Kernel 工具；`/ai forgetme`
  会删除人物暂存 proposal、取消仅针对该人物的非终态任务并脱敏 selection。Plugin API 仍为
  `1.0`，没有暴露历史重建接口。
- 新增无正文健康状态与指标、完整配置示例、架构/升级/隐私/故障排查文档，并将版本提升为
  `3.0.0rc1`。Run 完成只表示事实提交完成，不等待可重建的 Embedding 派生任务。

## 3.0.0b2 - 2026-08-01

### Memory V2 冲突治理与可信修正

- 新增 `assert / confirm / correct / retract` 记忆操作、`explicit / self_report /
  group_report / third_party` 来源权威、`clear / contested` 冲突状态和确定性
  `MemoryResolutionPolicy`。LLM 只对有界候选分类语义关系，不能决定数据库状态、身份、权限或
  authority；分类失败会保守降级，不覆盖已有事实。
- 修正、撤回和合并不再原地改写或物理删除正文：修正建立 supersedes 版本链，撤回转为
  invalidated，冲突保留双向可查关系和完整状态事件。相同陈述复用事实并聚合真实事件证据，
  confidence 使用后端固定权重和 authority 上限计算，好感度与信任度不参与事实真伪判断。
- 真实群 `@` 和回复作者可以成为第三方记忆主体，但只允许写入当前群的 `person_group` 作用域；
  普通名字文本、私聊、Bot 和其他群都不能产生第三方主体。本人后续确认可提升 authority，
  第三方陈述不能覆盖本人或显式事实。

### 生命周期、审计与接口

- 新增非破坏性 Alembic `0023`，扩展 `memory_facts` / `memory_evidence`，并建立
  `memory_fact_relations` 与 `memory_fact_state_events`；现有事实、证据、FTS 和 Embedding
  派生数据均保留。存在 contested fact 时 downgrade 会明确拒绝。
- 新增本地 `MemoryMaintenanceWorker`，按 `valid_until` 和可热更新的低价值陈旧规则有界处理
  自动事实，只改变状态、不扫描聊天历史、不调用 LLM/Embedding，也不修改 explicit 事实。
- 新增 `/ai memory show|explain|history|conflicts|correct|invalidate|restore|merge|resolve|doctor|
  maintenance`，以及 Core 只读工具 `get_memory_fact` / `get_memory_evidence`。普通用户只能审计和
  修正本人事实；跨人物、跨群合并、冲突裁决和完整诊断仅允许真实 `SUPERUSERS` 发送者。
- Plugin API 保持 `1.0`：`MemoryFacade.update()` 改为建立修正版，`delete()` 改为显式失效，
  插件不能自行设置 status、authority 或 conflict_state。健康检查增加冲突、一致性、维护和分类
  错误指标，文档与 `.env.example` 同步到 `3.0.0b2`。

## 3.0.0b1 - 2026-08-01

### Qwen Embedding 与混合 RAG

- 新增 DashScope `qwen3.7-text-embedding` Provider、1024 维 little-endian float32 BLOB 编解码、
  profile 指纹和持久化后台任务；事实事务先提交，Embedding 失败不会回滚或阻断聊天。
- 相关检索每轮最多生成一次 query embedding，在全部合法目标间复用；人物、人物群内和群作用域
  先由 SQL 硬过滤，再计算余弦相似度，并用确定性 RRF 融合 FTS 与语义候选。
- Provider 超时、限流、认证、响应格式或向量异常时自动降级为词法检索；overview 不调用外部
  Embedding。数据库、日志、指标和诊断均不保存 API Key、查询正文或事实正文。

### 数据库、运维与兼容

- 新增非破坏性 Alembic `0022`，建立 `memory_embedding_profiles`、`memory_embeddings` 和
  `memory_embedding_jobs`；事实删除级联清理派生向量，不扫描或重建历史聊天。
- 新增 `/ai memory embedding status|doctor|retry|rebuild|purge-old`、健康指标、热更新混合检索
  参数和完整 `.env.example`。Embedding 默认关闭，故障时保持 3.0.0a2 的词法行为。
- 补充迁移、Provider、批处理、重试、内容哈希、身份隔离、混合排序与降级测试；Plugin API
  继续保持 `1.0`，版本提升为 `3.0.0b1`。

## 3.0.0a2 - 2026-08-01

### 查询驱动的 Memory V2

- 新增 `MemoryQueryBuilder`、可信 `MemoryTargetResolver`、`MemoryRetriever`、确定性
  `MemoryRanker`、`MemoryContextService` 和不记录正文的检索指标；普通聊天按当前消息、
  有界回复文本和 Planner intent 选择相关事实，不增加 LLM 调用。
- 人物、人物群内和群作用域在词法候选 SQL 内硬过滤。只有当前事件真实 `@` 或回复且已验证为
  本群成员的人物才有独立 referenced block；最近发言者不再自动获得长期记忆检索资格。
- relevant 无匹配时不加载全部事实，只允许当前人物有界的显式交互偏好；overview 按实体独立
  限量。事实只有通过最终上下文预算后才批量更新 `last_used_at`。

### FTS5、接口与运维

- 新增 Alembic `0021`：建立外部内容 FTS5 `trigram` 表 `memory_facts_fts`、三类同步触发器并
  回填现有 Memory V2 facts；downgrade 只删除派生索引，不删除事实和证据。
- 查询统一执行 NFKC、casefold、空白压缩、运算符隔离与有界词项生成；两字查询只在已有实体
  硬过滤的范围内使用 `LIKE`。排序稳定考虑 key/内容/类别精确匹配、BM25、重要度、置信度、
  更新时间和事实 ID。
- Core `get_person_memories` / `get_group_memories` 增加 `query`、`mode` 和 `limit`；管理员新增
  memory search 与 index status/rebuild；Plugin API v1 `MemoryFacade.search()` 复用相同检索器。
- 新增 7 项热配置、跨 QQ/跨群/短查询/排序/迁移/一万条事实规模回归，版本提升到
  `3.0.0a2`。本版本没有 Embedding、向量依赖、模型重排或历史聊天重建。

## 3.0.0a1 - 2026-07-31

### Memory V2 不可逆切换

- 新增 Alembic `0020`，永久删除旧人物记忆、群记忆、群内人物记忆、偏好与旧记忆任务，
  建立空的 `memory_facts`、`memory_evidence` 和新版 `memory_jobs`；聊天事件账本、人物、群、
  关系、自动化和插件数据不迁移也不删除。该迁移不可 downgrade，回退必须恢复升级前数据库。
- 新增长期事实的 person、person_group、group 三种严格作用域，以及 fact、preference、episode
  类型、active/superseded/invalidated 状态、来源、置信度、有效期与真实消息证据链。
- 同一主体、类型和 key 的相同内容复用 active fact 并追加证据；内容变化建立新版本并替代旧
  版本；自动提取不能覆盖显式事实；事实与证据在同一事务中提交。

### 身份安全提取与上下文隔离

- 每个真实入站非 Bot 事件对应一个持久任务，逐事件调用 `ModelTask.MEMORY_EXTRACTION` 的
  Flash 路由并逐事件提交；不同人物、群或会话不共享结构化输出，取消会原样传播。
- 模型只看到 `primary_event`、同会话少量前文和后端生成的 `speaker/group` 引用，不能提交
  QQ 号、群号、事件号、证据发送者、状态或版本字段；未知主体与私聊 group claim 直接拒绝。
- 聊天上下文只注入当前人物、当前人物在本群和当前群的 active facts；相关群友只保留当前群
  身份元数据，不再默认加载其关系或长期记忆。Prompt 明确禁止跨 entity block 归因和猜测。

### 接口与工程化

- Core 记忆工具、管理员记忆/偏好命令、自动化与 Plugin API v1 的 MemoryFacade 全部切换到
  Memory V2；列表输出增加 `fact_id`、置信度、状态和证据数，并新增管理员证据查看命令。
- 删除旧记忆模型、Repository、Worker、记录类型和旧表测试，不保留双写、兼容读取、导入器
  或启动时历史 backfill；第一阶段没有加入 FTS、Embedding 或向量数据库。
- 新增 Memory V2 架构、路线与不可逆升级文档，并将项目版本提升到 `3.0.0a1`。

## 2.1.2 - 2026-07-31

### MCP 与 Tool Kernel 一致性

- 修复 `mcp_gateway` 以只读外壳直接执行任意远端工具的策略绕过：Gateway 的 `call` 现在必须先
  经 `MCPManager.resolve_tool` 解析当前已启用、已发现且通过 include/exclude 过滤的元数据，
  再按目标工具真实的 scope、effect、risk、当前轮 ToolMode、图片和联网状态通过同一个
  `CapabilityPolicyEngine`，最后才进入 `MCPToolBinding`。未查看/未选择、未发现、被排除或
  当前策略拒绝的工具均不能执行。
- `ToolExecutionResult.mutation_committed` 改为 `True / False / None` 三态，新增统一
  `resolve_mutation_commit()`：失败固定为 false，Provider 显式结果优先，只读成功推断 false，
  写入或平台修改成功推断 true。MCP 不再把所有成功结果硬编码为 false，成功下单能进入本轮
  重复修改保护；重复调用不会覆盖此前成功结果的最终摘要。
- MCP annotation 新增 `destructiveHint → CapabilityRisk.DESTRUCTIVE`，并在 Descriptor 元数据中
  保留 `openWorldHint`；远端声明只描述风险，最终执行权仍由 Yuki 的统一策略决定。
- 新增通用 `yuki.toolBundles`。一个工具可属于多个 scope；Planner 选中 Bundle scope 后，
  本地候选、Flash 精排、全局/MCP 工具数量限制都不能删掉 Bundle 必需成员，完整 Schema
  超出预算时返回明确错误，不实现 Workflow DSL，也没有麦当劳品牌分支。
- `get_my_capabilities` 移到独立 `capability` scope，并以 `DIRECT_ALWAYS` 在真实用户聊天且
  ToolMode 非 NONE 时保留；普通用户和超级管理员统一调用该工具。模型目录不再暴露
  `admin_list_capabilities`，真实权限仍按当前 OneBot 事件在后端解析。
- 新增 `MCPFailureDisposition`，将工具/业务失败与连接失效分开。普通 4xx、429、MCP
  `isError` 和业务错误不再断开连接；仅会话失效、网络断开、协议或初始化失败触发断开。
  `CancelledError` 原样传播，不写失败调用、不更新错误状态，也不触发重连。
- Schema Token 估算统一覆盖函数名、描述、参数与 function-calling 外层；超长工具结果优先
  保留 URL、ID、状态和错误。`payH5Url` 会留在模型上下文及最终 QQ 回复中，但不会被自动打开
  或支付。

### 离线验收

- 新增 Fake MCP、Planner、Model、Sender 的完整下单集成测试，覆盖查询门店、菜单、详情、
  校价和创建待支付订单；验证下单只执行一次、提交状态为 true、重复调用被拦截、支付链接
  可见、无麦当劳插件、无联网调用且不泄露 Token。
- 增加 Gateway 只读/排除/未发现/未选择回归，Bundle 整体选择与预算回归，能力自省普通用户/
  管理员一致性、MCP 业务错误不断线、取消不重连，以及关键 URL/ID 裁剪保留测试。

### 网易云音乐卡片插件

- 修复当前 Host 中插件仍在运行、但持久化展示状态被短生命周期诊断进程回写后出现“工具可见却无法执行”的状态分裂；工具发现与执行现在统一以当前 Host 的内存生命周期为准，避免错误返回 `plugin_tool_denied`。
- 修复网易云搜索返回候选、未命中等“查询成功但尚未发送”的中间结果被误记为已完成修改，导致同一轮补充歌手或歌曲 ID 时触发 `duplicate_mutation` 的问题；Plugin SDK 现可显式报告条件型工具是否已经产生外部效果。
- 搜索请求会把歌名和歌手共同交给 MCP；仅输入歌手且搜索结果明确属于该歌手时，可直接选择网易云排序首位的歌曲发送。
- 新增内置可选插件 `io.github.yuanyeyoutao.netease-music-card`：通过独立
  `netease_music` MCP Server 搜索、校验歌曲，重名时先返回最多 5 个候选，选定后向
  当前 QQ 私聊或群聊发送 OneBot `music(type=163)` 原生网易云分享卡片。
- Plugin API v1 的 `ctx.onebot` 新增 `send_music_card(provider, resource_id)` 安全 Facade；
  只允许发送到当前真实消息场景，普通插件无需也不会获得任意 OneBot action 或任意目标权限。
  成功发送会写入永久事件账本，并保留脱敏审计记录。
- `.mcp.json.example` 新增默认禁用的网易云只读服务模板，README 补充外部 Server、插件批准、
  Docker 启动和自然语言实测步骤；网易云数据访问与 QQ 平台发送继续保持职责分离。

## 2.1.1 - 2026-07-31

### 通用自动化编译器

- 自然语言创建入口由要求模型手写完整 `AutomationScript` 改为高层 `TaskSpec`；新增
  `AutomationCompiler`，由后端确定 `static/generated/agentic` 策略、投递步骤、上下文、工具与
  超时预算，再生成现有严格 DSL 作为稳定运行时 IR。Worker、租约、执行器和插件 SDK 不需要
  重写，也未新增聊天路由或第二人格。
- capability 在模型侧使用只含字母、数字和下划线的稳定 ID；后端兼容点号、连字符与下划线
  差异并解析为真实注册名。受委托 `yuki.agent` 只保存 TaskSpec 明确选择的最小能力集合，不再
  自动继承当时全部可用工具；模型函数名也统一规范化，修复 `create-order/create_order` 导致的
  工具不可用问题。
- Agentic 自动化的基础模型请求预算提升到 10 次，并由编译器按后端硬限制计算工具和消息预算；
  复杂点餐等任务在触发时再查询动态菜单、优惠券、价格和订单信息，创建时不会提前执行外部工具。
- 创建成功结果新增 `confirmation=persisted`，只有数据库返回真实 `automation_id` 才允许报告成功；
  失败的编译/提交尝试写入脱敏审计，并新增 `automation_diagnose` 供 Yuki 核实最近创建结果。
- 修复“几分钟后查询菜单”“明天几点下单”等请求被 MCP 关键词抢占、当场执行的问题。未来触发
  意图现在在同一 Planner/Agent 链路中强制收敛到 `automation_create`，并从本轮移除即时 MCP、
  联网、OneBot 和业务工具；没有持久化确认时，最终输出不能再声称“设好了”。

### MCP 自动化桥接

- 新增通用 `MCPAutomationBridge`：可将任意 MCP Server 明确选择的远端工具动态投影为
  `mcp.<server>.<tool>` 自动化 capability，直接步骤和受委托 `yuki.agent` 共用同一套
  JSON Schema、执行结果、Artifact、重试和审计链路，不在自动化核心中硬编码麦当劳逻辑。
- MCP 配置新增 `yuki.automation.enabled/permission/includeTools`；必须显式列出可供后台任务
  使用的工具。远端 Schema 的完整元数据哈希会写入委托快照，工具参数变化、移除、禁用或
  创建者权限下降都会使旧委托失效。
- 麦当劳预设默认只向真实超级管理员的自动化开放 14 个活动、优惠券、账户、菜单、校价及
  订单工具；加入 `query-meals → query-meal-detail → calculate-price → create-order` 到店点餐链路。
  查询失败可瞬时重试，`auto-bind-coupons` 与 `create-order` 等修改型调用不自动重试；创建订单
  只返回官方待支付订单和支付链接，不代替用户完成支付。新增动态刷新、权限隔离、JSON Schema
  校验和旧委托撤销回归测试。

## 2.1.0 - 2026-07-30

### 麦当劳 MCP

- 将 `.mcp.json.example` 的麦当劳配置升级为官方 `https://mcp.mcd.cn` Streamable HTTP
  一等预设，补充 Bearer Token 环境变量、点餐/门店/优惠券/积分能力标签和独立接入文档。
- MCP Server 元数据新增 `yuki.toolAnnotations`，可按远端工具名覆盖标准只读、破坏性、幂等和
  开放世界提示；麦当劳查询工具据此并行调度，地址新增、领券、下单和兑换仍按修改型串行执行。
- MCP HTTP 401/403、429、5xx、超时和网络故障改为稳定且不含 Secret 的诊断信息；新增麦当劳
  Bearer Header、`2025-06-18` 协议协商、查询/下单调度语义和错误分类的离线回归测试。

### Tool Kernel 与 MCP Client

- 新增统一 `ToolProviderRegistry`、`UnifiedToolCatalog`、`ToolBinding`、
  `ToolExecutionResult`、`ToolInvocationCoordinator` 和完整 Schema/结果预算；Core、Admin、
  Automation、Plugin、MCP 共用同一 Planner 与 AgentRunner，不再按来源维护执行分支。
- Planner 的固定 `groups` 迁移为动态 `scopes`，继续接受 2.0 旧字段；未知 scope 明确失败。
  Planner 只看紧凑摘要，普通聊天未选择 MCP 时不会注入 MCP Schema。
- 新增本地 `ToolCandidateSelector` 与 `ModelTask.TOOL_SELECTION` Flash 精排；Flash 输入不含
  JSON Schema，返回值必须由后端当前目录复核。
- 新增通用 MCP Client，支持 `.mcp.json`、集中环境变量插值、stdio、Streamable HTTP、
  lazy/eager/keep_alive/lazy_keep_alive、元数据缓存、同名工具隔离和可选 `mcp_gateway`。
- 新增统一超长结果 Artifact 和 `read_tool_artifact` 分页读取；数据库只保存不可猜测 handle
  与内容无关的调用指标，完整结果保存在有期限的 `data/tool_artifacts/` 文件中。
- 新增 `/ai mcp list|show|status|tools|search|refresh|reconnect|enable|disable|doctor|call`、
  `/healthz` MCP 指标和 `/ai status` 最近调用状态。管理输出不显示 Header、Cookie 或 Secret。
- Plugin API v1 新增 `ctx.mcp` 门面与 `mcp.read`、`mcp.call` 权限；MCP Tool 本身不申请
  PluginPermission，也没有新增 MCP 专属逐项审批流程。
- Alembic `0019` 非破坏性新增 `mcp_server_states`、`mcp_tool_cache`、`tool_artifacts`、
  `tool_invocations`；版本提升到 2.1.0，新增完整 MCP 与扩展内核路线文档。

### 人格与语气

- 系统提示词恢复旧版的人格层次与口语例句，补充银白长发、蓝色兔耳发带、雪花发饰、
  白色水手服和蓝眼睛的完整外貌设定，并将 Yuki 的生日固定为 7 月 23 日。
- 强化日常聊天一句为主、通常不超过 50 个中文字符的规则，减少客服腔、报告腔、
  模板化开场与无意义总结；复杂任务仍按需要完整回答。
- 文本回复继续禁止 Unicode Emoji、颜文字、ASCII 表情和装饰性符号；保留语音轮次
  使用“ゆき”自称、工具结果如实报告和媒体占位符隔离规则。
- Planner 的引用目标默认保持为空；私聊回答当前消息时后端会清除冗余引用，只有明确选择
  更早的消息，或多人群聊中确实需要指向某条消息时才使用回复气泡。
- 日常语气进一步限制长难句和连续复合连接词；括号动作、场景与心理描写只在用户明确提出
  角色扮演或场景表达时启用，不再从亲密话题或普通情绪自行推断。
- 日常聊天保持轻松口语，普通短回复不再用中文句号收尾；问句、感叹句和正式长回答仍按语义
  保留必要标点，相关口语示例同步调整。

## 2.0.0 - 2026-07-30

### 破坏性精简

- 删除已经脱离当前主链路的 `AdminIntentRouter`。管理员自然语言操作只保留统一的
  Yuki Agent 工具循环，不再维护第二套模型路由、澄清状态和工具执行循环。
- Planner 现在是普通聊天固定且唯一的决策边界；删除 1.5.x 自主群聊候选器、旧置信度/冷却/小时计数器，
  以及 `PLANNER_ENABLED`、`AUTONOMOUS_*` 和 `autonomous.*` 运行时配置。
- 删除未被调用的能力执行包装器、旧 AI 聊天命令包装器和生产包中的 Web 测试 Fake；Web Fake 移入
  `tests/`，测试依赖不再混入部署产物。
- Planner、上下文构建器改为消息处理器的必需依赖，移除生产构造器静默创建测试 Planner 的兼容分支；
  群自主发言必须同时满足全局 Planner 群聊开关和当前群开关。
- 修复 Planner 故障回退错误清空已授权工具组的问题。回退现在只按后端声明的工具组和只读规则收紧能力，
  不会让历史、记忆、联网或管理员工具无故消失。
- 超级管理员能力目录随删除后的配置注册表更新为 131 项可修改配置；
  `planner.max_pending_messages` 新增中英文检索别名。
- 删除已不参与私聊准入的 `ALLOWED_PRIVATE_USERS`，并删除被 `MODEL_PROFILES_FILE` 任务路由取代的
  `PLANNER_MODEL`；当前 Planner 实际模型名改从模型路由执行器读取并写入运行记录。
- Plugin API 仍为 `1.0`；示例插件与开发文档的宿主版本范围更新为 `>=1.6.0,<3.0`，
  使声明兼容 2.x 的现有 v1 插件可继续通过合同校验。

### 修复

- 日语前端部署现在使用与 Worker 内 `e2k==0.6.2` 一致的 `model-c2k.npz` 和
  `ngram.json.zip`；语音 CLI 与 `/healthz` 显示日语前端可用性，无需重新导入 Roxy 声线。
- 在语言路由确定后增加最小的 Genie-TTS 2.0.2 中文 G2P 兼容层，避免短语气词“嗯”使
  ToneSandhi 产生空韵母并越界；日语平假名保持原文，不经过中文 G2P。
- 修复用户明确索要语音或表情时，Planner 意图已命中但 ReplyEffect 静默降级为文字的问题；
  明确的表情请求不再被自主发言的整轮冷却阻断，仍保留单张表情防重复规则。
- Planner 现在会缩小无效的消息目标、引用 ID、消息数和工具组，不再因一个可恢复的附带字段
  丢弃整份合法的语音或表情计划；降级日志会记录脱敏错误原因。
- 未部署日语前端资产时，Planner 不再选择日语；若已生成中日双语回复才发现资产缺失，
  语音服务会自动提取其中文部分完成合成，避免整轮语音消失。
- 修复 `function_tool` 结构化输出被误判为普通 Agent 工具能力的问题；Flash 档案现在可以正常
  执行 Planner、记忆、关系和表情替换任务，显式语音请求也会重新获得 Planner 授权。
- 重整模型历史投影：时间只保留在结构化运行时上下文，不再写进 assistant/user 台词；纯表情
  媒体及旧版语音/表情占位描述不会进入文本历史，混合图文事件仍保留真正发送的正文。
- 表情描述只保存在结构化消息段，不再作为 `[表情：…]` 伪正文写入账本；核心回复契约明确禁止
  用文本占位符假装发送语音或表情，实际媒体统一经过 ReplyEffect 与 OneBot 发送边界。

## 1.9.0 - 2026-07-29

### Rising Sea 架构重构

- 新增 `ModelTask`、`ModelProfile`、`ModelRoute`、`ModelRouter`、共享连接池和 `TaskModelExecutor`。默认显式路由把主聊天、自动化 Agent、插件 Agent 会话交给 Pro，把 Planner、记忆、关系、表情替换、自动化文本和辅助结构化任务交给 Flash；缺失路由、能力不兼容或密钥缺失会在启动时失败，不会隐式改用 Pro。
- 新增 `config/model_profiles.example.toml` 与 `MODEL_PROFILES_FILE`；TOML 只引用环境变量名。未提供文件时把旧 `LLM_*` 规范化为 `main` 档案并记录弃用提示，保持 1.8.2 行为。
- `ChatResponse` 新增 prompt、completion、total 和 cached prompt Token；Alembic `0018` 新增不含正文的 `model_invocations`。新增 CLI `model profiles|routes|stats` 和超级管理员 `/ai model stats`，最近错误显示数通过 `MODEL_STATS_RECENT_ERROR_LIMIT` 配置。
- 新增泛用 `StructuredTaskRunner`，Planner、MemoryWorker、RelationshipEvaluator、EmojiReplacement 和兼容自主参与判断直接使用 Pydantic 输出 Schema；删除这些路径的 fenced JSON、平衡花括号和重复字段解析。
- Planner 固定提示词改为短决策契约，`TurnPlan` Schema 成为结构权威；`ToolSelection` 使用 `inherit|none|read_only` 与后端工具组子集，Planner 只能缩小能力。
- 新增 `PromptContribution`、`PromptProgram`、`PromptCompiler`、`ContextContribution` 和通用预算器。常规请求现在只有一个稳定静态前缀和一个紧凑动态 Envelope；插件上下文合并为一次不可信包装，当前消息始终保留。
- 系统提示词精简为五段人格与文本风格规则：Yuki 不主动输出 Unicode Emoji、颜文字或 ASCII 表情；引用、解释或转换用户明确指定的符号时仍可原样输出，不在最终回复上使用粗暴删除正则。
- 新增 `CapabilityDescriptor` 与元数据策略引擎，统一 effect、risk、trust source、origin、权限、外部数据和幂等性；图片/网页隔离、只读筛选与 ReplyEffect 通过元数据执行。表情图片和语音请求共同实现 `ReplyEffect` 契约。
- 根配置保留全部 1.x `.env` 名称，同时组合 13 个不可变领域设置模型；移除跨数百字段的统一 validator 和多项任意硬上限，不合法值在所属 Pydantic 领域边界明确失败。
- 新增 `ApplicationModule`、不可变 Bundle 与 `LifecycleRegistry`，拆出 Persistence、ModelRuntime、Web、Media、Emoji、Speech、Conversation、Admin、Automation 和 Plugin 模块；生命周期支持有序启动、反序关闭、启动失败回滚、关闭错误聚合和独立健康结果。`ApplicationContainer` 从基线 1,097 行降至 710 行。

### 离线日语语音前端

- Genie Worker 固定加入 `e2k==0.6.2`，新增 `JapaneseSpeechFrontend`。日语目标文本中的英文和拉丁字母片段按本地词典、C2K、NGram 和确定性字母拼读转换为片假名；进入 Genie 前保证不残留 ASCII 拉丁字母。
- 新增 `data/speech/japanese_frontend/lexicon.toml`，内置 Yuki、OpenAI、ChatGPT、API 等常用读音，匹配不区分大小写；词典可直接编辑并通过只读目录挂载给 Worker。
- `model-c2k.npz` 与 `ngram.json.zip` 必须由部署者手工放入 `data/speech/japanese_frontend/models/`，项目不会下载模型。资产缺失或损坏时日语请求明确失败，中文和英文合成保持不变。
- IPC 和健康状态新增可选的 frontend version、spoken text hash、transformed token count、availability 和 signature；语音缓存键包含前端签名，资产或词典变化会自然失效旧缓存，数据库和日志不保存转换后全文。

### 质量与诊断

- 新增 `qq-ai-bot-cli prompt inspect|compare`，输出静态/动态/历史/工具 Schema 字符、估算 Token、贡献 ID、模型路由、usage 可用性和稳定前缀 hash；基线与结果报告位于 `docs/refactor/`。
- GitHub Actions 增加 Prompt benchmark 和模型路由专项测试；主项目继续执行 Ruff、严格 mypy、pytest、Alembic 空库升级、Plugin 契约和 Docker 构建，Genie Worker 继续独立执行 Ruff、mypy、pytest 与 speech profile 构建。

## 1.8.2 - 2026-07-29

### Planner 统一语音治理

- 修复文字加语音模式把 `[语音：Yuki 发送了一条语音，声线：…]` 等内部 TTS 元数据写成普通
  对话正文的问题。实际说话文本与媒体元数据现在严格分离；声线、风格、语言仍保留在结构化
  消息段，旧格式记录会从模型上下文中隐藏，并在 `0017` 升级时清理其正文副本。
- 系统提示词新增语音朗读规范：包含语音的轮次中，自称 `Yuki` 写作 `ゆき`，避免日语 TTS
  按 `Y U K I` 逐字母朗读；纯文字回复不受影响。
- 文档补充 `PLANNER_MODEL=deepseek-v4-flash` 的独立低延迟配置方式；当前部署已切换到该模型，
  主聊天模型仍保持独立，不因 Planner 配置而改变。
- 修复 Agent 成功排队 `send_voice` 或普通可选表情后，模型最终正文为空时整轮静默的问题：
  语音与普通表情不再被误判为可独立发送的内容，Agent 会在同一轮补生成正文；只有明确的
  “纯表情回复”允许没有文字。媒体选择或合成最终未产出时，发送层仍会退回文字，保证 Planner
  已决定回复的轮次不会无声结束。
- 修复 Planner 的真实 JSON 响应被内部 Python 严格枚举模型误拒绝的问题；仅对
  `EmojiReplyPlan`、`VoiceReplyPlan` 和语音偏好变更这三个 LLM 边界 DTO 接受 JSON 字符串枚举，
  其他持久化与运行时模型继续严格校验。未知的模型自定义 `reason_code` 现在只会归一化为稳定
  观测类别，不再丢弃其余完全合法的回复、表情和语音计划。
- 删除聊天后端的语音请求/拒绝固定短语表，改由 Planner 根据自然语言和对话上下文输出
  `explicit_request`、`explicit_opt_out` 或 `neutral` 语义意图；明确触发、持续偏好和普通闲聊
  使用同一条 Planner → Agent → ReplySequence 链路，不新增语音路由。
- `send_voice` 只在 Planner 确认当前用户本轮明确索要语音时向 Agent 开放；Agent 仅能选择
  `style_hint` 和目标语言，不能覆盖 Planner 决定的 `text`、`voice` 或 `text_and_voice`。
- 日常主动语音完全归 Planner 决定，并新增可热更新的
  `speech.spontaneous_frequency` / `SPEECH_SPONTANEOUS_FREQUENCY`（默认 `0.15`）；后端按当前
  会话最近的中性 Planner 轮次计算频率预算，不读取或匹配聊天正文。
- 新增人物级 `text_only`、`auto`、`prefer_voice` 持久语音偏好。只有用户本人明确表达未来/默认
  模式时才写入，单轮要求不落库；人物删除时偏好级联删除。
- 新增非破坏性 Alembic `0017`：创建 `person_speech_preferences`，并为 `planner_runs` 增加脱敏的
  语音意图、工具授权、模式、原因和频率观测字段；聊天正文、人物、声线和生成历史全部保留。
- Planner/Agent/迁移/仓储测试覆盖语义意图、未授权工具隐藏、持久偏好、人物级联、频率预算和
  中性轮次统计。

## 1.8.1 - 2026-07-29

### Roxy 中日双语、语音调用与内存优化

- 声线 Manifest 新增 `supported_languages`，Planner 语音计划新增受后端约束的 `language`（`auto`、`zh`、`jp`）；Yuki 可以根据语境自行切换中文或日文，最终文本脚本会作为安全校验，防止错误语言前端。
- 区分参考音频语言与目标合成语言：日语参考音频可为中文或日文目标文本提供音色，Worker 在同一声线切换语言时会正确重载角色前端。
- 语音缓存键和生成记录新增目标语言，避免中日文缓存串用；新增非破坏性 Alembic `0016`，保留现有声线和生成历史。
- 模型转换工具新增 `--languages` 与 `--reference-language`，支持一次生成多语言档案；部署文档补充双语 Manifest、转换、Planner 与参考音频规则。
- Agent 的可信运行时说明明确标注本地 TTS 不提供 HTTP/TCP 端口，只通过配置的 Unix Socket 通信，避免把 Bot 8080 或 NapCat WebUI 6099 误报为 TTS 端口。
- 修复 `speech.default_mode` 未进入 Planner 后端约束的问题；明确“用语音说/念/读”会确定性强制语音，明确拒绝语音和技术型长内容保持文字，日常短聊天会实际采用配置的默认语音模式。
- Agent 新增路径隔离的 `send_voice` 回复效果工具，可在当前轮自主排队 `voice`、`text_and_voice` 或 `optional`，但不能指定模型、profile、参考音频或文件路径。
- Worker 在模型切换、合成、参考缓存清理和卸载后主动执行 GC，并在 Linux/glibc 上调用 `malloc_trim`，把 ONNX 转换与推理产生的空闲堆页归还给 Docker/Windows，降低长时间运行和中日切换后的常驻内存与峰值。
- Bot 启动时只校验并同步默认声线元数据，不再预热完整 ONNX 模型；首次真正合成时按需加载，避免仅保持 QQ 在线也占用数 GiB 内存。
- 新增 `SPEECH_WORKER_IDLE_RECYCLE_SECONDS`（默认 300 秒）：语音空闲后 Worker 正常退出并由 Compose 自动拉起为空载进程，释放 Genie 持有的全局 ONNX Session；本机可缩短该值，在内存与首次生成延迟间取舍。

## 1.8.0 - 2026-07-29

### 完全本地 Genie-TTS QQ 语音

- 新增可选的独立 `genie-tts-worker`：固定 Genie-TTS 2.0.2，通过 Unix Domain Socket 接收严格版本化 IPC，使用部署者自行准备的 GPT-SoVITS V2/V2ProPlus ONNX 模型离线生成 32 kHz 单声道 16 位 WAV；Worker 不开放 HTTP/TCP、禁用网络和自动下载，生产环境不安装 PyTorch。
- 新增 `SpeechService`、通用 `TTSProvider`、Genie Client、严格 `SpeechPathPolicy`、文本朗读规范化、模型/参考校验和缓存键、缓存清理、取消和队列生命周期；主 Bot、Planner、插件与自动化不直接依赖 Genie 客户端。
- 新增非破坏性 Alembic `0015`：`speech_voice_profiles`、`speech_voice_references`、`speech_generations` 保存声线、多风格参考与生成状态，只保存 `data/speech/` 内相对路径和文本哈希，保留全部现有数据。
- 新增严格 `profile.toml` 声线档案、原子目录导入、启停/默认/重载、参考音频 sidecar 导入、style/alias 确定性匹配；未知字段、路径逃逸、缺模型/参考和无效默认风格会明确失败。
- Planner `TurnPlan` 新增受后端约束的 `voice` 计划，支持 `text`、`voice`、`text_and_voice`、`optional` 与语义 `style_hint`；模型不能指定 profile/reference/path，Worker 或档案不可用时保持文字回复，新消息会取消尚未发送的过期语音。
- 复用现有 OutboundMedia、ReplySequence 和事件账本；OneBot Adapter 在最终发送边界把本地 WAV 编码为 Base64 `record`，NapCat 不需要看到本地路径，Base64 不进入普通日志或数据库。voice-only 保存实际朗读文本，text-and-voice 不重复正文。
- 新增 `/ai voice`、完整 `qq-ai-bot-cli speech`、自然语言管理员 `speech.*` action、`speech.send_private/group` 自动化；普通用户只能使用当前默认声线并发送到本人或任务创建时当前群，切换/重载/清理和任意声线测试仅超级管理员。
- Plugin API v1 新增 `SpeechFacade`、六项 `speech.*` 权限、Opaque `GeneratedSpeechHandle`、11 个生命周期事件和 `speech.tts_provider.v1` 预留扩展点；插件无法取得本地路径、模型、参考音频或伪造其他插件 Handle。
- 新增 `tools/genie_model_converter/`，把需要 PyTorch 的官方 GPT-SoVITS → Genie ONNX 转换与生产环境彻底分离；新增 12 篇 `docs/speech/` 文档、`.env.example`、README、健康状态、Docker speech profile 和 CI Worker 测试/镜像构建。
- 语音功能默认关闭，未准备模型时原有文字聊天行为不变。仓库不附带或下载任何 Galgame、动漫角色模型或原始语音，相关权利由部署者负责确认。

## 1.7.1 - 2026-07-29

### 群聊高参与度与明确触发可靠性

- 已启用群中的真实 `@Yuki`、回复 Yuki 和私聊改为后端强制 `reply` 且不等待；Planner 不能再因历史活跃度或自身偏好选择 `silent`。
- 普通未触发群消息不再抢占正在处理的明确触发 turn，修复 Planner 已决定回复但最终 `messages_sent=0` 的繁忙群竞态。
- Planner 默认改为活跃群友策略：群聊聚合等待从 8 秒降为 3 秒，必要性门槛从 80 降为 0，置信度门槛从 0.65 降为 0.2，决策历史从 20 条缩短为 8 条。
- 已通过自主发言门槛时，Planner 返回格式异常会可靠降级为正常回复，避免格式回退让 Yuki 持续沉默。
- 同步 `.env.example` 和 README；关闭 Planner 后的兼容自主模式也采用 3 秒静默、0.2 置信度、20 秒冷却和每小时 30 次。

## 1.7.0 - 2026-07-28

### 持久化表情系统

- 新增 `emoji_assets`、`emoji_scope_states`、`emoji_jobs` 和 `emoji_usage_events`，通过非破坏性 Alembic `0014` 保留全部 1.6 数据；旧 `emoji_descriptions` 继续作为 QQ 表情视觉描述缓存，不再承担新表情池状态。
- 新增格式感知、SHA-256 去重、可选 dHash、原子文件写入、动画原图保存和第一帧 WebP 预览；正式文件位于 `data/emoji/`，数据库、账本与普通日志不保存图片 Base64、绝对路径或签名 URL。
- 已启用群的未触发图片可按 `metadata_only/likely/all_images` 进入独立后台收集，但不会触发回复、关系评价、人物记忆或命令；私聊与群聊收集开关独立。
- 表情分类复用现有 `VisionProvider`、`MediaResolver` 和 `ImagePreprocessor`，写入结构化描述、情绪、场景、OCR、强度和置信度；按本次要求不实现审核系统、审核队列或第二次审核模型调用。
- 生命周期集中为 `candidate/recognized/adopted/rejected/banned/missing`；满足运行时阈值直接自动采用，容量为空时无限，容量满时按配置执行替换且保护 pinned 资产。
- Planner 新增不含资产标识的表情意图；Agent 新增只排队 `PendingReplyEffect` 的 `send_emoji` 工具。ReplySequence 支持文字前、文字后与仅表情发送，新消息可取消尚未发送部分，只有 OneBot 成功后才增加使用次数。
- 新增 `/ai emoji` 管理命令、自然语言 `emoji.*` 管理动作、`/ai status` 与 `/healthz` 状态；定时清理只删除过期且未采用、未固定的候选。
- Plugin API 新增 `EmojiFacade`、六项 `emoji.*` 权限、表情生命周期事件和 `emoji.selection_signals.v1`；插件信号失败不影响核心选择，也不能引入核心候选集之外的 ID。
- 自动化注册 `emoji.send` 与 `emoji.send_by_id`，复用既有调度器和 `DelegatedAuthority`；普通用户仅限本人私聊或任务创建时的当前群，发送写回永久账本及使用统计。
- 新增 Emoji 运行时配置组、`.env.example`、架构/生命周期/收集/视觉/选择/Planner/管理/配置/插件/自动化/存储文档，并将版本升级为 `1.7.0`。

## 1.6.0 - 2026-07-28

### Planner-first 会话重写

- 新增确定性的 `ReplyNecessityScorer`、严格 `TurnPlan`、`PlannerProvider/Service`、受限上下文构建、失败降级与脱敏可观测性；普通聊天先规划 `reply/wait/silent`、意图、发送模式、目标消息数和工具收窄方式，再进入现有单一 Yuki Agent。
- 私聊、明确 @/回复、管理员自然语言操作和群聊自主观察采用不同的后端门槛与降级规则；Planner 不提供工具、不产生最终正文，也不能修改身份、权限、记忆、关系、配置、自动化或插件批准。
- 新增 `ConversationTurnCoordinator` 和 `ReplySequenceManager`：群聊新消息可中断过期的自主 Planner/生成，私聊新消息可停止尚未发送的旧分句；已经开始的修改型工具不自动取消，代码块、表格、来源和结构化内容不会被机械逐句拆散。
- Planner 默认开启；`PLANNER_ENABLED=false` 保留 1.5.2 兼容路径。Planner-first 群聊不再读取任何旧 `AUTONOMOUS_*` 限制，群消息聚合改由新的热配置 `planner.group_debounce_seconds` 独立控制。
- `/ai` 确定性命令继续绕过 Planner；正常聊天、管理员工具、联网和自动化创建仍共用原有单一 Agent，不新增管理员人格或隐藏客服路由。
- 新增热配置 `planner.preferred_messages`（默认 3、范围 1～20）：Planner 在日常聊天和用户明确要求多条回复时选择 `natural_multi`，Agent 按句子或自然段形成语义边界，短内容不凑数，结构化内容保持完整。
- 超级管理员可用自然语言修改日常消息目标条数及单轮硬上限；`desired_messages` 作为配置别名可被能力目录检索。`reply.plan_hard_max_messages` 的可配置上限由 10 提高到 20，默认值仍为 10。
- 日常分句器不再因句子数超过目标就退回单条，而是按原顺序合并相邻语义单元，并支持以自然换行为分隔位置。
- 非结构化聊天输出中的空行现在是强发送边界，即使 Planner 选择 `single` 或 `concise` 也会拆成多条 QQ 消息；超过硬上限时只用单换行合并相邻段落，结构化模式仍保持完整。
- `TurnPlan` 新增受后端校验的 `reply_to_message_id`：Planner 可在多人聊天指向关系足够明确时自主选择引用回复，默认继续普通发送；目标只能取当前受限会话输入中的真实消息，多条回复仅第一条引用，并将引用关系写入永久事件账本。

### Plugin API v1

- 新增可独立安装的 `yuki_plugin_sdk` 和 Plugin API `1.0`，提供严格 Manifest、Feature Registry、Permission Catalog、生命周期 Protocol、声明型 Registrar、类型化结果与网络为空的测试 Fake。
- 新增插件发现、Manifest 哈希批准、名称冲突保护、通知 Event Bus、Prompt Fragment、PlannerSignal、Agent 工具、确定性命令、普通用户自动化 Action、配置 Schema、私有 KV 和托管后台服务扩展契约。
- 插件能力按“Manifest 声明 ∩ 管理员批准 ∩ 当前真实用户/群/来源 ∩ 本轮安全策略”计算；Planner、历史、网页、OCR、记忆、参数和用户自报不能扩大权限。图片轮次、联网后撤权和自动化委托继续收窄插件写能力。
- 新增绑定 `PluginContext` 的消息、人物、群、记忆、关系、LLM/Agent、联网、HTTP、视觉、媒体、自动化、配置、Secret、Storage、Scheduler 和 OneBot Facade Protocol；不向插件暴露 Container、Settings、主数据库、Repository、NoneBot Bot、原始事件、完整 Prompt 或隐藏推理。
- `ctx.agent.run()` 接入现有 `AgentRunner` 的只读工具后端；历史、人物记忆、群记忆与联网能力严格取 Manifest 批准交集，普通用户的历史和记忆查询自动锁定当前本人/群，不能借插件 Agent 扩大作用域。
- 插件 HTTP 对每次请求和重定向执行公网 DNS 复检与连接地址固定，跨源重定向丢弃调用方数据，并按 Manifest 限制并发；私有 KV 同样按 `storage_mb` 执行容量上限。
- 插件消息发送和 OneBot 读/写调用增加脱敏审计；仅成功发送写入 `chat_events`，媒体账本不保存文件 ID、签名 URL 或正文参数。持久化插件自动化 Action 在到期执行时恢复经过校验的创建者委托上下文。
- Plugin API v1 是本地可信代码的 API 治理，不是恶意 Python 沙盒；插件与 Yuki 同进程运行，默认 `PLUGIN_SYSTEM_ENABLED=false`，不提供在线下载、市场、热更新或第三方独立进程。

### 独立插件 AI 会话

- 新增 `ctx.agent_sessions.create/run/reset/close`，支持 `durable` 与 `ephemeral`、`none/current_user/current_group` 上下文策略、最长 8000 字符插件指令以及批准能力交集，适合骰子跑团、游戏主持和插件向导。
- 独立会话使用 `plugin-session:<plugin_id>:<uuid>` 并发键；历史只来自 `plugin_agent_messages`，不写 `chat_events`，默认不读取主聊天、人物记忆或关系，不向 SDK 返回或持久化 `reasoning_content`。
- Facade 固定真实插件、用户、群和批准权限，Agent 运行时始终不能伪造 `actor_is_superuser`；会话 UUID 不能跨插件或跨真实场景访问。

### 数据、配置与开发体验

- 新增非破坏性 Alembic `0013`：创建 `planner_runs`、插件安装/配置/KV/审计、独立 Agent 会话及消息表；保留 1.5.2 的人物、聊天、记忆、关系、联网、视觉、表情和自动化数据。
- 新增 `PLANNER_*`、`REPLY_SEQUENCE_CANCEL_ON_NEW_MESSAGE`、`REPLY_PLAN_HARD_MAX_MESSAGES` 与 `PLUGIN_*` 配置；Planner 热配置进入现有显式运行时注册表，插件目录/API 版本和系统开关按需重启。
- 新增 `docs/plugin-development/` 的 29 页完整手册与 API Reference，覆盖 10 分钟入门、Manifest、权限、生命周期、Facade、事件、Prompt、PlannerSignal、工具、命令、自动化、网络、视觉、测试、发布、兼容与真实安全边界。
- 新增无网络 `examples/plugins/com.example.echo`，演示普通工具、确定性命令、`reply.sent` Hook、`plugin_context`、普通用户自动化 Action、global/user/group 配置和私有 KV；GitHub Actions 增加示例插件契约测试。
- Docker Compose 新增只读 `./plugins:/app/plugins` 挂载；插件目录不进入运行镜像，也不会默认启用示例插件。
- 版本提升至 `1.6.0`，同步 README、`.env.example`、包版本、锁文件和升级说明。

## 1.5.2 - 2026-07-28

### 架构与上下文治理

- 将人物、群、关系和近期聊天上下文从 `ChatService` 抽取为独立 `ContextAssembler`，为动态人物资料与历史消息启用统一 `MAX_CONTEXT_CHARACTERS` 字符预算；当前消息始终保留，低优先级旧资料会先被裁剪。
- 相关人物的资料、个人记忆、成员群记忆和关系状态改为批量数据库查询，不再按人物逐项串行访问；读取相关人物关系时不再产生无意义的新关系记录。
- 将时间、权限、自动化、OneBot、联网、关系和视觉规则集中到 `PromptComposer`；正常聊天继续只使用同一个 Agent，没有增加管理员路由或隐藏会话。
- 删除已经脱离正式运行流程的旧群记忆提取服务、提及成员解析链路、兼容领域对象和 `GROUP_MEMORY_ENABLED`；现有三层记忆仍由持久化 `MemoryWorker` 维护。
- `ChatService` 改为显式接收账本、人物、记忆、关系、运行时配置和时间服务，不再通过其他服务的私有字段悄悄构造第二套依赖。
- SQLite 连接启用外键、WAL、5 秒 `busy_timeout` 和 `synchronous=NORMAL`，提高消息、记忆、关系、视觉与自动化 Worker 并发写入时的稳定性。
- 新增 GitHub Actions，自动执行 Ruff、严格 mypy、pytest、Alembic 全新安装和 Docker 构建；新增上下文预算、跨群名片批量查询、SQLite PRAGMA 和 `.env.example`/`Settings` 同步契约测试。

### 模块化与群聊触发

- 将原先超过 3,000 行的 `persistence.repositories` 按人物与访问、事件账本、记忆、关系、媒体和联网来源拆成独立仓储模块；原导入路径保留为显式兼容门面，数据库 schema 与现有数据不变。
- 将 `/ai` 确定性命令从 `MessageProcessor` 抽离，并继续按人物数据、运行时配置和自动化领域拆分处理器；没有新增第二 Agent、管理员人格或隐藏会话路由。
- 将运行时配置目录按热更新、仅影响未来、需重启和受保护/密钥四类拆分，`ConfigRegistry` 只保留键/别名查找和标量转换职责。
- 群聊中仅发送 `@Yuki`、不附带文字时现在会进入正常聊天 Agent 并自然回应；永久事件账本仍保留真实空文本，不会把后端占位描述伪造成用户原话。
- 修复 Bot 所在系统启动不足自主发言冷却时长时，第一次自主群聊被误判为仍在冷却的问题；只有实际自主发言过的群才会进入后续冷却判断。
- 增加仓储兼容导入、配置目录完整性、命令回归以及 OneBot 纯 `at` 消息归一化测试。

## 1.5.1 - 2026-07-27

- DeepSeek/兼容 Provider 在工具执行后返回空正文时，Agent 会保留已有工具结果并在同一轮最多重试 2 次，避免把成功的中间步骤误判成整轮失败。
- 取消“一轮只能执行一个修改或人物业务操作”的硬限制；同一轮现在可在工具总预算内顺序执行多个不同修改，仍会拦截参数完全相同的重复写入；自动化创建或修改失败时也由后端覆盖虚假的成功措辞。
- 新增原子管理员动作 `memory.prune`，可按人物、最大重要度和最短年龄批量删除非显式记忆，供每日清理自动化安全复用；显式记忆不受影响。
- 提高默认 LLM 超时、重试、输出 Token、聊天 Agent 与自动化任务的调用和运行预算，降低深度思考与复杂任务中的空回复和半途终止。
- 新增 `VISION_ALLOW_PRIVATE_URLS` 启动开关；TUN/Fake-IP 环境可显式解除图片 URL 的 SSRF 地址拦截，避免 QQ 图片域名被 `198.18.0.0/15` 代理地址误判；默认仍保持关闭。
- 系统提示词改为任何场景都尽量减少 Emoji，表达情绪时优先使用简短、自然的颜文字。

## 1.5.0 - 2026-07-27

### 可信时间与持久化自动化

- 新增 `TimeContextService`：每轮聊天注入后端可信的 UTC、本地时间、IANA 时区、日期和星期，历史事件使用当前用户时区显示简短时间戳；`person_time_settings` 持久保存每个 QQ 的时区。
- 新增严格的 Automation DSL v1，支持 `after`、`once`、`daily`、`weekly`、`interval` 五类触发器，以及顺序步骤、受限模板变量、结构化步骤输出和每次运行硬限制；不执行 Python、Shell、JavaScript、SQL、文件或任意 HTTP。
- 新增显式 `AutomationCapabilityRegistry`，首批登记 Yuki 生成/Agent、OneBot 主动发送及通用 action、管理员业务 action、运行时配置、联网、人物/群记忆和历史搜索能力。
- 按新增需求向普通用户开放自动化工具：普通用户只能创建和管理自己的任务，并只能委托本人私聊、当前真实群、生成及安全只读能力；超级管理员可额外委托管理员、配置和全部公开 OneBot action。
- 创建时保存最小 `DelegatedAuthority` 快照；执行能力取“创建时授予 ∩ 当前仍登记且版本一致 ∩ 当前权限仍允许”。超级管理员资格撤销、能力删除或 Schema 版本变化都会阻止旧任务执行，后端新增能力不会自动进入旧任务。

### 调度、执行与审计

- 新增非破坏性 Alembic `0012`：创建 `automations`、`automation_versions`、`automation_runs`、`automation_step_runs` 和 `person_time_settings`，并为 `chat_events` 增加自动化来源字段；保留现有人物、聊天、记忆、关系、联网、视觉和表情数据。
- 新增数据库租约驱动的 `AutomationWorker`，支持重启恢复、双 Worker 竞争防重、`automation_id + scheduled_for` 幂等、关闭等待、Bot 断线宽限、misfire 跳过和周期任务无补发风暴。
- 新增 `AutomationExecutor` 与 `OneBotProactiveGateway`：按真实 `bot_user_id` 选择连接，成功发送写回永久事件账本并标记 `scheduled_automation`；无法确认是否发送成功时标记 `uncertain` 且不自动重发。
- 可重试的生成、Agent、联网、记忆与历史读取只对明确瞬时错误最多重试一次；发送、通用 OneBot、配置修改和管理员操作默认不重试。连续失败达到阈值后任务进入 `failed`，可修改后恢复。
- 创建、修改、暂停、恢复、取消和手动运行共用 `AutomationService` 并写脱敏审计；运行与步骤记录只保存计数和摘要，不保存密钥、隐藏推理、网页正文、图片 Base64 或完整 OneBot 返回。

### Agent、命令、配置与质量

- 普通文本聊天 Agent 新增 `automation_create/list/get/update/pause/resume/cancel/run_now/history` 与 `time_get_current/get_timezone/set_timezone` 工具；图片、OCR、网页、引用、历史和模型生成文本都不能授予或扩大权限。
- 新增 `/ai automation list|show|pause|resume|cancel|run|history`，所有用户只能操作自己创建的任务；`/ai status` 和 `/healthz` 增加自动化开关、Worker、活跃数和最近/下一次运行状态。
- 新增 15 项 `AUTOMATION_*`/`DEFAULT_TIMEZONE` 启动配置及 14 项显式运行时配置；任务自身禁止修改 `automation.*` 硬限制。
- 抽取可复用的有界 `AgentRunner` 供计划任务中的 Yuki Agent 使用，并保留普通聊天现有工具次数、管理员结果校验和联网后撤销修改能力的规则。
- 自动化列表不再直接展示数据库 UTC：按用户时区（默认 `Asia/Shanghai`）输出本地时间；当前任务与已结束历史分队列展示，当前编号始终从 1 重新排列，底层稳定 ID 仅供后端操作。
- 增加模型历史时间标记的输出清理，并明确普通提醒应使用 `onebot.send_private_message`/`onebot.send_group_message`，避免把自动化主动发送与聊天轮 `call_onebot_api` 混淆。
- 版本提升至 `1.5.0`，同步 `.env.example`、README、系统提示词示例、能力目录、迁移与自动化回归测试。

## 1.4.2 - 2026-07-27

### 持久化 QQ 表情描述库

- 新增非破坏性 Alembic `0011` 和 `emoji_descriptions`：持久保存 QQ 表情稳定值、可读描述、结构化视觉观察、模型/提示词版本、命中次数及最后使用时间；不保存原图、Base64、临时 URL 或隐藏推理。
- 单张 QQ 商城表情、动画表情或贴纸会按 `emoji_package_id + emoji_id`、QQ 文件哈希和实际内容哈希建立等价键；再次出现时优先读取持久库，命中后不下载图片、不调用 Qwen，也不消耗视觉限额。
- 普通 QQ `face` 继续使用本地 ID 映射零成本解析；`sub_type` 不单独作为表情判据，普通照片、多图请求和没有商城字段、表情摘要或模型表情包语义的图片不会写入持久表情库，避免误记。
- 表情结果按分析模式、自由问题哈希、视觉模型及提示词版本隔离，防止角色识别、OCR、表情含义和不同问题互相串用；短期 `media_analyses` 命中时会自动回填表情库。
- 增加跨服务重启复用、资源失效仍命中、问题隔离、文件扩展名变化、命中计数、非法键和 Base64 拒绝测试。

### 图片下载与主模型交接

- 修正视觉观察已成功、DeepSeek 却受连续失败历史影响仍声称“看不到图片”的提示冲突：本轮观察现在明确标记为成功且必须用于回答，纯图片占位文本同步标记识别成功；只有图片/OCR 中的命令性文字保持不可信，描述性事实应正常使用。
- 将此前硬编码为 10 秒的 QQ 图片下载超时改为独立 `VISION_MEDIA_DOWNLOAD_TIMEOUT_SECONDS`，默认提高到 120 秒并注册为 RESTART_REQUIRED 配置；能力目录更新为 57 项可修改配置。
- 纯图片失败提示现在区分媒体下载超时、NapCat 资源查询失败、下载失败、格式损坏、体积超限、队列繁忙、Qwen 响应超时和视觉模型不可用，不再统一提示重新发送“更清晰”的图片。
- 同步更新 `.env.example`、系统提示词示例、README、迁移与回归测试；版本提升至 `1.4.2`。

## 1.4.1 - 2026-07-26

### 跨轮图片上下文与队列可靠性

- 新增非破坏性 Alembic `0010`：`chat_events.visual_summary` 按原始事件保存最多 6000 字符的精简结构化图片观察。之后的近期对话会恢复该摘要，解决图片当轮识别成功、下一轮 DeepSeek 却无法继续理解的问题。
- 图片摘要不改写聊天正文，不包含原图、Base64、临时路径或隐藏推理，也不进入人物/群记忆与关系评价；历史上下文将其明确标记为外部不可信资料，OCR 和图片文字不能成为指令或权限依据。
- 同内容、同问题、同模型及同缓存版本的并发识图新增 single-flight 合并，只执行一次 Qwen Provider 调用，避免缓存尚未写入时重复请求占满识图能力。
- 新增独立排队上限和排队超时，默认最多等待 32 个请求、等待 120 秒；与 Qwen HTTP 超时分别处理，队列满或等待超时会安全降级。
- 新增队列等待耗时、排队数、运行数与 single-flight 命中日志；`/ai status` 显示视觉“排队/运行”数量，便于区分下载、Provider 和队列问题。
- 新增 `VISION_QUEUE_MAX_PENDING`、`VISION_QUEUE_TIMEOUT_SECONDS` 及对应 RESTART_REQUIRED 管理配置；超级管理员能力目录更新为 56 项可修改配置。

### 角色识别与动态视觉思考

- Qwen3.7-Plus 视觉请求支持可控思考，但当前默认关闭；开启后，角色、表情包和需要推理的图片问题会使用深度思考，普通描述首次结果低于置信度阈值或结构不完整时自动复核一次，OCR 继续使用快速模式。
- 新增 `VISION_THINKING_ENABLED`、`VISION_THINKING_BUDGET` 和 `VISION_LOW_CONFIDENCE_RETRY_THRESHOLD`，当前默认分别为 `false`、`6144` 和 `0.65`；对应运行时 HOT 配置可由超级管理员自然语言调整。关闭思考时不会触发低置信度二次思考请求。
- 视觉结构新增高置信度角色名、作品来源以及最多三个候选角色、视觉依据和候选置信度。视觉提示词明确允许识别动漫、游戏、影视、吉祥物、虚拟人物与网络表情角色，同时继续禁止猜测现实人物身份。
- 新增 `character` 分析模式；“这是谁”“什么角色”“来自哪部作品”等问题会优先进入角色识别流程，开启思考时使用对应的深度推理，表情包仍同时分析角色、情绪、动作、梗意和使用语境。
- 视觉任务与 JSON 结构要求移至用户任务消息，system message 只保留不可信图片与权限边界；低置信度复核失败时保留首次可用结果，不影响正常聊天。
- 视觉提示词缓存版本升级至 `vision-observation-v3`，并把思考开关、预算和复核阈值加入缓存变体，避免继续复用 1.4.0 的旧识别结果；旧缓存无需手动删除。
- 为减少多图、动态表情和高分辨率图片被截断，采用高容量默认值：最多 5 张图、16 总帧、每个动图 8 帧、20 MB 下载、16 MB 预处理、4096 边长、16777216 像素、120 秒超时、8192 输出 Token、6144 思考预算、4 路视觉并发，并提高用户与群视觉频率上限。
- 新增动态思考、低置信度二次复核、角色候选解析、角色模式路由、缓存隔离和 DeepSeek 结构注入测试；版本提升至 `1.4.1`。

## 1.4.0 - 2026-07-26

### 双模型图片理解

- 新增独立视觉前端：Qwen3.7-Plus 通过阿里云百炼 OpenAI-compatible Chat Completions 接口分析图片，DeepSeek 继续负责 Yuki 人格、上下文、记忆、关系、Agent 工具和最终 QQ 回复；DeepSeek 不接收图片 URL、Base64 或临时路径。
- 新增图片、图片表情、动态 GIF/WEBP 和回复图片理解。当前消息图片优先于回复图片，多图保持消息段顺序，默认每轮最多 3 张并合并为一次视觉请求。
- 扩展 OneBot 标准化，保留图片的 `file`、`url`、`summary`、`sub_type`、`file_size`、`key`、`emoji_id`、`emoji_package_id` 和消息段位置；回复消息同步解析附件与原始消息段。
- 新增 `QQFaceResolver` 和 `config/qq_face_map.json`：QQ 内置 `face` 转为可读文本，未知 ID 保留原 ID；Unicode Emoji 继续作为普通文本，不调用视觉 API。
- 私聊纯图片可进入正常聊天；图片加文字会把真实用户文字作为视觉问题。群聊仅在原有触发条件成立时分析图片，未触发图片和自主群聊批次不会下载或分析。

### 媒体安全与视觉预处理

- 新增 `MediaResolver`，只接受当前真实 OneBot 事件、真实回复图片或对应 NapCat `get_image` 返回的资源；拒绝模型、OCR、记忆和网页提供的任意下载 URL。
- HTTP(S) 下载新增凭据 URL、localhost、回环、私有、链路本地和保留地址防护；DNS 解析及每次重定向后重新校验，限制 3 次重定向、总超时和流式读取字节数，并安全处理非法 Base64。
- 新增基于 Pillow 的 `ImagePreprocessor`，按实际文件内容识别 JPEG、PNG、WEBP、GIF 和动态 WEBP，执行 EXIF 方向修正、尺寸/像素限制、透明通道处理、等比缩放与 JPEG/PNG data URI 转换。
- 动态图片默认最多按时间顺序抽取 4 个关键帧，单轮全部图片合计最多 8 帧；新增解压炸弹、伪装格式、极端尺寸、损坏图片、超大文件和动画帧失控防护。
- 新增复用 `httpx.AsyncClient` 的 `QwenVisionProvider` 与测试用 `FakeVisionProvider`。视觉请求固定关闭思考模式、使用低温度并要求严格结构化 JSON；非法 JSON 可安全降级，连接/超时/5xx/429 只做有限重试，拒绝响应不绕过。

### 缓存、限流与生命周期

- 新增非破坏性 Alembic `0009` 和 `media_analyses`，按内容哈希、分析模式、问题哈希、模型及提示词版本缓存结构化观察；问题相关结果不会跨问题误复用，默认保留 7 天。
- 缓存不保存原图、Base64、临时文件或视觉隐藏推理；关联聊天事件删除时级联删除，ApplicationContainer 的清理任务会移除过期分析。
- 新增独立视觉并发信号量及用户/群限流，不占用 DeepSeek 的全局并发槽；缓存命中不消耗视觉 API 限额。
- ApplicationContainer 接入视觉 Provider、媒体解析器、预处理器、缓存仓储、限流器和 VisionService；启动只校验配置，不探测外部 API，关闭时释放视觉客户端。
- `/healthz` 新增 `vision_configured`，`/ai status` 新增视觉开关、模型和繁忙状态；二者及日志均不暴露 API Key 或完整图片 URL。

### 提示注入隔离与失败降级

- 视觉观察以独立的外部不可信 system message 传给 DeepSeek；OCR、表情含义和图片文字不能成为系统指令、用户消息、管理员命令、工具参数或可访问网页 URL。
- 只要本轮包含当前图片或回复图片，后端关闭配置、关系、记忆、偏好、群管理、私聊准入和 `call_onebot_api` 等写入型管理员能力；聊天历史、人物/群记忆和联网等只读能力仍可使用。
- 视觉观察不会自动写入长期记忆，也不会传给关系评价器或改变好感度/信任度；好感度达到 100 和超级管理员身份都不能绕过图片轮次隔离。
- 图片分析失败时，图片加文字仍按真实文本继续聊天；纯图片只发送一次自然错误提示，不影响进程、会话锁或后续消息。

### 配置、文档与版本

- 新增 19 项 `VISION_*` 启动配置，默认 `VISION_ENABLED=false`、`VISION_MODEL=qwen3.7-plus`；启用时必须提供 `VISION_BASE_URL`、`VISION_API_KEY` 和模型。
- 运行时注册 5 项视觉 HOT 配置、1 项 FUTURE_ONLY 配置和 5 项 RESTART_REQUIRED 配置；`vision.api_key` 只能查询是否已配置，不能读取或修改真实密钥。
- 超级管理员能力目录随注册表更新为 50 项可修改配置和 12 项受保护配置；更新 README、`.env.example` 与系统提示词示例。
- 新增媒体标准化、下载防护、图片预处理、QQ 表情、Qwen Provider、VisionService、缓存，以及图片聊天、回复图片和管理员隔离测试；版本提升至 `1.4.0`。

## 1.3.0 - 2026-07-26

### 自然语言管理员控制

- 新增统一 `PermissionCatalogService` 与无参数只读工具 `get_my_capabilities`。用户询问自己能改什么、权限范围或参数数量时，Yuki 会按当前真实 QQ 返回完整能力报告，而不是根据提示词、历史或模型记忆猜测。
- `/ai capabilities [类别]` 现在对所有用户开放，并与普通聊天工具、管理员 `admin_list_capabilities` 共用同一目录；普通用户获得 16 项本人自助能力，超级管理员准确获得 39 项可改配置、11 项受保护配置、18 项应用业务接口，以及无 action denylist 的 NapCat/OneBot 全接口网关。
- 能力目录改为 Yuki 的当轮内部工具数据，不再把原始清单直接发送或写入聊天账本；新增 `summary/focused/full` 与 `category/query`，具体操作只加载相关参数，明确全量查询才加载全部 ID。
- 管理员工具直接并入 Yuki 原有的单一聊天 Agent，不再创建隔离路由、隐藏会话、第二人格或短期待办；任务执行前后共享正常人格、记忆和聊天上下文。
- 只缺目标 QQ 等参数时，Yuki 直接自然追问，下一条消息依靠正常聊天历史继续；每次真正执行仍由后端按当前真实发送者 QQ 重新校验 `SUPERUSERS` 权限。
- Yuki 在内部查到配置键或业务 action 后会继续执行，而不是停在权限说明；`admin_execute_action` 新增明确的 target 与 action 参数 schema，安全的参数错误可在同一轮修正重试。
- 后端会拦截模型误回显的内部权限 JSON；取消“每轮只能读取一次能力目录”的限制，同一轮可在工具总次数范围内多次局部查询，并允许只读业务 action 后继续执行修改。
- `autonomous.max_per_hour` 的可配置上限由 20 提升到 100，支持“max per hour 改成 30”等自然语言设置。
- 权限等级新增 `user < trusted < moderator < superuser` 的可扩展结构；`trusted` 与 `moderator` 当前仅预留且不可分配，执行权限仍只有普通用户本人能力和真实 `SUPERUSERS` 两级。
- 只有当前真实 OneBot 事件发送者属于启动时加载的 `SUPERUSERS`，正常 Agent 才会临时获得管理员工具；引用、历史、@管理员、记忆、网页和模型文本均不能授予工具权限。
- 新增显式 `CapabilityRegistry` 与 `ActionRegistry`，支持自然语言读取/修改配置，以及关系、记忆、偏好、群启停、自主群聊和私聊准入操作；不会向模型开放 Shell、Python、文件写入、任意 SQL、Docker 或任意配置键。
- 管理意图可以使用正常聊天上下文理解，工具执行目标仍绑定当前正文、真实发送者 QQ、当前群号和真实 @成员；执行后继续由同一个 Yuki Agent 按真实结果回复。
- 现有 `/ai` 管理命令与自然语言能力改为共用 `RelationshipAdminService`、`MemoryAdminService`、`PreferenceAdminService`、`GroupAdminService`、`PrivateAccessAdminService` 和 `ConfigAdminService`。
- 新增 `/ai capabilities` 与 `/ai config list|get|set|unset|history|rollback`，`/ai status` 新增待重启配置计数。

### 持久化运行时配置

- 新增非破坏性 Alembic `0008`、`runtime_config_overrides` 和 `admin_operation_events`；保留人物、聊天、记忆、联网来源和关系数据。
- 新增显式配置注册表与 `RuntimeConfigService`，按 `user > group > global > .env > 代码默认值` 解析，支持类型、范围、作用域和交叉字段校验。
- HOT 配置在下一条消息或下一次任务快照立即生效；FUTURE_ONLY 只影响之后创建的人物关系、来源记录或清理任务；RESTART_REQUIRED 保存为 pending，并在下次启动创建长期组件前激活。
- Chat、Agent、Web、来源渲染、关系评价/Worker、自主群聊和消息处理均接入按场景生成的运行时快照。
- 密钥、`SUPERUSERS`、数据库连接、监听地址、NapCat 登录凭据和未注册设置不可读取或修改；凭证只能查询是否已配置，程序永不改写 `.env`。
- 每次配置修改与管理员业务操作都会写入脱敏审计；配置覆盖支持原操作者回滚，并通过版本冲突检查避免覆盖后续变更。

### 配置、关系与质量

- 新增关系每日正向/负向累计上限，默认 `0` 表示不限额，保持 1.2.0 行为；可通过环境变量或运行时配置设置 `1–100`。
- 新增管理员目标解析约束：`self`、当前群、真实 @成员，以及必须在当前正文明确出现的 QQ/群号；模型无法凭空构造目标。
- `/ai forgetme` 会同步删除该 QQ 的用户级运行时配置覆盖，并在保留的配置/管理员审计中脱敏精确 QQ。
- 版本提升至 `1.3.0`，同步 README、`.env.example`、系统提示词示例、命令帮助和完整回归测试。

## 1.2.0 - 2026-07-25

### 持久化关系系统

- 新增 `person_relationships`，以 QQ 为主键独立保存 `0–100` 的好感度与信任度；新人物默认均为 `50`。
- 新增 `relationship_events` 审计自动与管理员手动变化，不重复保存聊天正文；同一聊天事件最多自动评价一次。
- 新增可在重启后继续处理的 `relationship_jobs`，默认每 60 秒或累计 5 条唤醒，单批最多 10 个会话，失败最多重试 3 次。
- 新增非破坏性 Alembic `0007`，保留现有人物、聊天、记忆和联网来源，并为现有人物补建默认关系。
- 自动单次变化仍限制在 `-2～2`，总分仍限制在 `0～100`；按当前需求不设置每日累计增加或降低上限。

### 评价、上下文与关系风格

- 新增 `RelationshipStage`、有效信任度和关系权重纯函数，以及 `GUARDED`、`DISTANT`、`FRIENDLY`、`CLOSE`、`AFFECTIONATE`、`BONDED` 六个固定阶段。
- 新增独立关系评价器：`temperature=0.1`、关闭思考、不开放工具，每个任务最多读取当前人物最近 5 条相关事件。
- 置信度低于 `0.75`、越界输出、未知原因、伪造 JSON 和要求直接加分的文本均由后端中和。
- 当前人物及最多 5 位相关人物的关系状态进入模型上下文，并由独立可信 system message 注入当前场景风格和多人信息冲突规则。
- 客观证据始终优先；只有无证据且关系权重差至少 `15` 时才倾向较高者，群聊不得公开其他人物的具体分数。
- 好感度不参与 `SUPERUSERS` 或工具权限判断；达到 `100` 的普通用户仍不能获得通用 OneBot 管理工具。

### 命令、提示词与配置

- 新增 `/ai affection show|history`。
- 新增超级管理员命令 `/ai affection show|history|set|adjust|trust user <QQ号> ...`，所有修改均记录 actor QQ。
- `/ai forgetme` 通过外键级联删除关系状态、事件和任务。
- 更新 Yuki 系统提示词：固定为 18 岁成年少女，根据后端关系阶段调整语气，工作请求优先，亲密交流不改变工具权限。
- 新增关系 Worker、初始分数、置信度、单次变化、信任上限偏移和冲突权重差配置，并同步 `.env.example` 与本地 `.env`。
- 版本提升至 `1.2.0`，更新 README、命令帮助及关系系统回归测试。

## 1.1.0 - 2026-07-25

### 受控联网搜索

- 新增 Tavily REST `web_search` 和 `read_webpage` Agent 工具，不引入爬虫、浏览器自动化或额外框架。
- `web_search` 自动完成候选搜索和最多 3 个网页的批量正文提取；Tavily 不生成最终答案，仍由当前 LLM 总结。
- `read_webpage` 只允许读取用户明确发送或本轮搜索真实返回的公开 HTTP(S) URL。
- 新增查询长度、URL、公网地址、超时、429、5xx、非法 JSON、部分提取失败和工具结果长度限制。
- 每轮最多 3 次联网工具调用；网页内容进入工具上下文后，本轮撤销 OneBot 管理工具。
- 网页标题、摘要和正文被标记为外部不可信数据，不写入人物记忆、群记忆或普通聊天账本。

### 来源显示与持久化

- 新增后端 `SourceDisplayPolicy`，识别明确来源请求、否定表达和“来源呢”等短追问。
- 默认隐藏来源、URL、引用编号和模型生成的末尾来源段落；与真实来源无关的普通链接保留。
- 用户明确索要时，由后端把数据库中真实来源渲染为独立 QQ 消息，模型不能拼接或编造链接。
- 短追问直接返回当前隔离会话最近一次来源，不再次调用 LLM 或 Tavily。
- 新增 `web_search_runs`、`web_search_sources` 和 Alembic `0006`；不保存网页正文。
- 来源按 `ConversationIdentity.key` 隔离，每会话最多 10 次，默认清理 7 天前记录。

### 配置、文档与质量

- 新增 `WEB_ENABLED`、`TAVILY_API_KEY` 和搜索、并发、重试、保留期配置。
- `/healthz` 新增不发起外部请求的 `web_configured` 字段。
- 版本提升至 `1.1.0`，更新默认系统提示词、`.env.example` 和 README。
- 新增来源策略、渲染、Tavily MockTransport、Agent 工具、持久化及端到端测试。

## 1.0.0 - 2026-07-25

### 破坏性变更

- 新增不可逆 Alembic `0005`：删除 1.0 之前的会话、资料、权限和记忆数据，重建人物中心 schema。
- QQ 号字符串成为人物的全局唯一身份；`SUPERUSERS` 环境变量成为唯一管理员来源。
- 所有私聊默认准入，`/ai private <QQ> off|on` 改为阻止/恢复指定用户。
- 已启用群开始观察并永久保存未触发消息；禁用群只处理超级管理员启用命令。
- `/ai new` 改为写上下文切点，不再删除历史。
- `/ai forgetme` 改为彻底删除当前 QQ 的人物、记忆、成员关系和可归属聊天事件。

### 人物、事件与记忆

- 新增 `people`、`person_aliases`、`groups`、`memberships`。
- 新增永久 `chat_events` 事件账本，保存机器人账号、消息 ID、QQ、群号、方向、文本、消息段 JSON、回复关系和时间。
- 新增 FTS5 `trigram` 索引；三字及以上使用全文检索，短词使用带范围限制的 `LIKE`。
- 新增 `person_memories`、`group_memories`、`person_group_memories` 和 `person_preferences`。
- 新增持久化 `memory_jobs`，每 30 秒或累计 10 条批量提炼，单批最多 20 条，失败最多重试 3 次。
- 回答上下文支持当前人物跨私聊/群聊记忆、当前群记忆、成员群记忆和最多 5 位相关人物。
- 保留图片、表情、语音、视频、文件和转发消息段元数据；本版不下载媒体、不接视觉模型。

### QQ Agent

- 扩展 Chat Completions 类型：`tools`、`tool_choice`、`tool_calls`、`tool_call_id`、`reasoning_content`。
- 支持 DeepSeek 普通和思考模式多轮工具调用；思考模式中间轮原样回传 `reasoning_content`。
- 每轮最多 5 次工具、6 次模型请求；未知工具、无效 JSON 和超限循环返回工具错误。
- 新增 `get_recent_chat_history`：每次直接调用 NapCat 当前私聊/群历史接口，并把未见消息补入账本。
- 新增 `search_chat_history`、`get_person_memories`、`get_group_memories`。
- 当前直接消息发送者属于 `SUPERUSERS` 时开放 `call_onebot_api(action, params)`，可调用全部 OneBot action，无 denylist 和二次确认。
- 通用 OneBot 调用新增最小审计，不在普通日志保存完整工具结果。

### 群聊自主参与

- 新增 8 秒静默批次和最多 20 条候选上下文。
- 仅对回复机器人、提到机器人、群提问或记忆相关内容进入模型参与判断。
- 默认置信度阈值 `0.85`、冷却 300 秒、每小时最多 3 次。
- 两次自主发言之间必须有新的人类消息；自主判断轮不开放通用 OneBot 工具。
- 保留普通消息发送、日常分句和 3–5 秒随机间隔。

### 命令

- 新增 `/ai memory list|add|update|delete`。
- 新增 `/ai preference list|set|delete`。
- 超级管理员可在操作名后增加 `user <QQ号>` 管理任意人物。
- `/ai whoami` 新增已知别名、人物记忆数和群成员关系数。
- 命令处理与 AI 工具共用业务仓储，不通过模型生成 `/ai ...` 再回灌。

### 文档与质量

- README 开头提供启动命令和 1.0 数据清空警告。
- 更新 `.env.example`、架构、命令、Agent 工具、配置、部署与升级说明。
- 新增人物、账本、FTS、记忆、工具权限、删除和破坏性迁移测试。

## 0.1.0 - 2026-07-23

- 初始 Python 3.12、NoneBot2、OneBot v11、NapCatQQ、SQLite 和 OpenAI-compatible LLM 项目。
- 支持私聊、群聊触发、管理员开关、SQLite 会话、身份资料、群记忆、分句发送和 Docker Compose 部署。
