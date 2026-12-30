---
name: diagnostics
kind: feature
summary: 排查：查一次对话到底发生了什么、组件健不健康、一条管理命令有没有成功。
keywords: 排查, 诊断, 出错了, 为什么失败, 日志, 查原因, 健康, trace, health, 报错, debug, execution_trace.retention_days, /ai admin operation, 日志在哪里看, 怎么那么慢, 为什么慢
---
## 做什么

- 看各组件是否正常。
- 查一轮对话里实际发了什么请求、用了哪些工具、消息送到没有。
- 查一条管理命令的结果。

## 怎么说

先在聊天里问：

- “刚才怎么那么慢？”“刚才为什么没回我？”她会用平常的话说明等了什么、模型和工具各花多久、有没有出错、送到没有。
- “哪些功能没打开，缺什么？”

也可以发命令：

- `/ai status`：当前平台通不通、主模型、是否在处理、定时安排、待重启的设置和版本。
- `/ai admin status` 查看各平台连接、排队和等待中的任务、备用模型、近期错误、磁盘和告警。
- `/ai admin update` 查询 GitHub 的最新正式版，只比较版本。
- `/ai admin operation show <操作ID>`：某次管理操作的结果。
- 用 `/ai admin operation retry <操作ID>` 重试 Dream 里失败的组，或用 `/ai admin operation cancel <操作ID>` 停止整理。编号是 dream: 加任务 ID。重试会产生费用，已完成的组保留原结果。普通配置回执只可查。
- `/ai admin work show <任务ID>`：某个任务停在哪。
- `/ai admin status features`：逐项检查聊天、备用模型、图片、视频、语音识别、语义记忆、画图、联网搜索、电脑连接和定时任务。这里只看配置与连接，不向供应商试发请求。

服务器上能看得更细：

- `yuki admin health`：各组件状态。
- 部署者可以请求 `/livez` 确认服务进程还能回应，用 `/healthz` 查看数据库读取和写入是否可用，以及平台、工作调度、记忆整理、插件和看门狗等状态。读取正常不能证明还能写入。
- `yuki admin trace turn <ID>`：一轮对话的全过程，加 `--content` 看内容。也可以按任务或消息查：`yuki admin trace work <ID>`、`yuki admin trace event <ID>`。
- 程序日志：在部署目录运行 docker compose logs bot。

更多服务器命令见[服务器命令](server-commands.md)。

## 查这一轮的经过

用 `yuki("trace")` 看当前会话上一轮的时间线，`yuki("trace list")` 找更早的轮次。例如 `/ai admin trace 128` 看编号 128 的一轮，`/ai admin trace 128 31-` 从第 31 步接着看。在私聊里用 `/ai admin trace 128 5` 看第 5 步，末尾再加页码翻页。多次相同的工具调用在概览里会合并，详情按各自原来的步骤编号查。时间线只能说明记录过什么，缺记录的时段要如实说明。

查回复慢时，先看私聊里的模型步骤详情。订阅授权和续期单独计时。每次请求收到响应头和首块正文的时间，都从开始调用 HTTP 客户端算起，两项不能相加。首块可能只是心跳。再看每条消息的送达步骤，里面有该条消息从调用平台到拿到回执的耗时。缺少计时的步骤不能按零秒计算。

超级管理员用 `/ai admin logs` 查最近 24 小时的错误类别和编号，不含聊天正文。要看最近两小时的第二页，用 `/ai admin logs 2 2`。

## 谁能用

状态和有哪些能力，所有人都能查。“刚才那一轮怎么了”，每个人能查自己的。涉及参数和结果的步骤详情只在私聊里返回。查看别人触发的过程或错误日志需要超级管理员资格。

## 限制

- 过程记录默认留 14 天，由 `execution_trace.retention_days` 决定，见 `/ai admin config list diagnostics`。
- 记录里看不到密钥，也看不到模型的内部思考。

## 相关

按现象找原因，见[出问题先看哪里](arch-troubleshooting.md)。
