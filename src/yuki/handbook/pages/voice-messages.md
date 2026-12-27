---
name: voice-messages
kind: feature
summary: 语音消息：她能听懂别人发来的语音，但不会发语音。
keywords: 语音转写协议, 独立语音连接, 语音配置重启, model connection asr, 语音, 听语音, 语音转文字, 转写, 录音, 说话, 语音识别, 发语音, 语音条, asr, speech, voice, asr.enabled
---
## 做什么

私聊的语音，和群里本来就会触发她的语音，会先转成文字，再当作普通消息处理。引用一条语音问她也可以。转写的文字会存进聊天记录，以后能搜到。

## 怎么说

直接发语音。或者引用别人的语音问“他说了什么？”

## 谁能用

所有人。

## 限制

- 只能听，不能发语音，也没有朗读功能。
- 需要一条能用的转写连接。安装时会用聊天的密钥试一次，能用就自动接上。没有接上时她会直接说听不了。
- 默认一条最长 180 秒、最大 10 MB。识别失败不会反复重试，会告诉你。
- 转写可能听错。听错了，直接用文字更正。
- 语音里念出命令不会执行。

## 怎样更换独立语音连接

还没有独立连接时，超级管理员本人可在私聊用[自动接入](models.md)试连语音转写，成功后随新模型一起保存。只添加供应商会保留已有连接。若要求切换主会话以外的用途，已启用的语音转写会在新连接试连通过后切换，停用的连接保持停用。修改独立连接后要重启。

超级管理员用 `/ai admin model connection add asr main <模型ID>` 沿用已有 API 配置 main 的地址和密钥。用 `/ai admin model connection edit asr model <模型ID>` 换型号。

- 单独给语音转写换密钥，超级管理员本人私聊发 `/ai secret connection asr <密钥>`，请及时撤回平台原消息。重启后生效。
- `/ai admin model connection edit asr protocol audio_transcriptions` 选择音频转写接口。用 `/ai admin model connection edit asr protocol chat_completions` 选聊天音频接口。其他选项有 deepseek、minimax、xai、gemini，按服务商要求填写。
- `/ai admin model connection disable asr` 停用，改成 enable 再开。用 `/ai admin model connection delete asr` 移除独立连接，保留密钥并恢复原语音设置。
- `/ai admin model connection show` 查看已保存的设置。独立连接的开关、型号和协议优先于对应的全局设置，重启后生效。

## 相关设置

`/ai admin config list asr`：`asr.enabled`、`asr.model`、`asr.max_duration_seconds` 等，改完要重启才生效。
