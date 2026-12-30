---
name: coding-agents
kind: feature
summary: 编码 Agent：让她调用你电脑上的 Codex、Claude Code 等，派活、盯进度、接着做。
keywords: codex, Codex 订阅, 订阅额度, 重置额度, 剩余额度, claude, claude code, antigravity, gemini cli, opencode, 编码 agent, 写代码, 派给 codex, 委派, 盯着, 接手会话, agent, acp, 让 claude 做
---
## 做什么

- 派活给你电脑上的编码 Agent，可以同时派几个。
- 看进度，回答它们的提问和权限请求，方向不对就叫停。
- 接着以前的会话往下做，也能从一个会话分叉出新的。
- 盯着你自己开的会话，做完了提醒你。
- 你明确要求时，接手你开的会话。

## 怎么说

- “让 Codex 修一下这个仓库的测试，修好你先看一遍。”
- “用 Claude Code 做，模型用你平时那个就行。”
- “盯着我终端里那个会话，跑完告诉我。”
- “只准它改这个文件夹，不许联网。”
- “现在哪些电脑和 Agent 在线？有哪些活还在跑？”
- “电脑上的 Codex 还剩多少额度，什么时候重置？”

在私聊里用 `/ai admin agent` 查看自己能用的电脑和 Agent，命令后面加名称可缩小范围。只有在线的电脑会报告操作系统和连接器版本。连接器可以转达 Claude Code 当前会话提供的可选模型，机主和该 Agent 的被授权人都能查。会话未建立、旧连接器没有上报或设备离线时，模型显示为“未报告”。

用支持额度查询的连接器 0.10.15 和本机 Codex，本人私聊可以直接问，也可以用 `/ai admin agent limits <实例ID>`，编号从上面的列表里取。她用 `yuki("agent limits <实例ID>")` 查那台电脑上的 Codex，列出各窗口的剩余百分比、重置时间和获取时间。百分比由 Codex 取整，服务端报告的限制另列。用不了主模型时仍可手动发命令。电脑离线、连接器不支持或没查到，都不表示额度用完。借用的实例不能查。

私聊里用 `yuki("delegation list")` 找到进行中的委派，`yuki("delegation stop <委派 ID>")` 请求停止。是否真的停下要看电脑回报，已有的文件改动会保留。

## 谁能用

电脑的主人。别人要主人授权，见[共享电脑和 Agent](sharing.md)。

## 支持哪些

Codex 和 Claude Code 是原生接入。支持 ACP v1 的其他 Agent 都能接，比如 Antigravity、Gemini CLI、OpenCode。需要你自己在电脑上装好并登录。

## 限制

- 要先在那台电脑上连接，见[你的电脑](your-computer.md)。电脑不在线就派不出去。
- **默认是完整权限**，和你自己在电脑上用一样。想限制就在交代时说清楚能写哪里、能不能联网、哪些命令不用问。
- 做到一半想补充：Codex 能直接插进这一轮；Claude Code 先排队；其他的大多等这一轮结束。
- 用的是你自己的 Agent 账号和额度。
- 盯着看的时候，她绝不替你发言或点批准。

## 相关

工具：`start_subtask`、`message_task`、`get_tasks(agents)`。原理见[委派怎样运转](arch-delegation.md)。
