---
name: voice-messages
kind: feature
summary: 语音消息：她能听懂别人发来的语音，但不会发语音。
keywords: 语音转写协议, 独立语音连接, 语音在线配置, model connection asr, 语音, 听语音, 语音转文字, 转写, 录音, 说话, 语音识别, 发语音, 语音条, asr, speech, voice, asr.enabled
---
## 做什么

私聊发语音、群里明确叫她，或已有任务正在等这条消息时，她会把语音转成文字。关掉群里自动接话也不影响这些情况。

群里其他语音，她只在有接话机会时转写。群里允许免提及、打开自动接话、关闭语义判断时，连续几条语音都能成为同一次回复的材料，所以会逐条转写。只旁听时她保留消息和附件，没有转写就搜不到里面说的话。原语音还可用时，可以引用它问她说了什么。

## 怎么说

直接发语音。或者引用别人的语音问“他说了什么？”

## 谁能用

所有人。

## 限制

- 只能听，不能发语音，也没有朗读功能。
- 需要一条能用的转写连接。安装向导只试文字连接，语音转写需另行配置。
- 默认一条最长 180 秒、最大 10 MB。识别失败不会反复重试。直接找她时，如果只有语音又没听清，她会告诉你。没人叫她时不会在群里报错。
- 转写可能听错。听错了，直接用文字更正。
- 语音里念出命令不会执行。

## 怎样更换独立语音连接

需要添加或更换语音转写时，告诉她要改的连接、服务和型号，见[模型](models.md)。单独添加供应商不会更改语音设置。修改独立连接或它的密钥后，从下一条语音开始生效。

超级管理员用 `/ai admin model connection add asr main <模型ID>` 沿用已有 API 配置 main 的地址和密钥。用 `/ai admin model connection edit asr model <模型ID>` 换型号。

- 单独给语音转写换密钥，超级管理员本人私聊发 `/ai secret connection asr <密钥>`，请及时撤回平台原消息。
- `/ai admin model connection edit asr protocol audio_transcriptions` 选择音频转写接口。用 `/ai admin model connection edit asr protocol chat_completions` 选聊天音频接口。其他选项有 deepseek、minimax、xai、gemini，按服务商要求填写。
- `/ai admin model connection disable asr` 停用，改成 enable 再开。用 `/ai admin model connection delete asr` 移除独立连接，保留密钥并恢复原语音设置。
- `/ai admin model connection show` 查看已保存的设置。独立连接的开关、型号和协议优先于对应的全局设置。

## 相关设置

超级管理员可以直接说“把每段语音上限改成 120 秒”。`asr.max_duration_seconds`、下载上限、超时和队列设置都能在线调整。已经接收的语音沿用原来的转写协议和时限，降低并发不会中断正在转写的语音。

用 `/ai admin config list asr` 查全局设置。没有独立语音连接时，`asr.enabled`、`asr.model` 和 `asr.protocol` 的修改也会从下一条语音开始生效。`asr.base_url` 需要重启。
