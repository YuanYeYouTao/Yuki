---
name: chatgpt-plan
kind: feature
summary: ChatGPT 订阅：用 ChatGPT 账号的额度来聊天，怎么登录、有什么上限。
keywords: chatgpt, 订阅, plus, pro, 不用 api key, 登录 chatgpt, 额度, 额度用完, 周上限, oauth, gpt 订阅, codex 额度
---
## 做什么

主对话可以走 ChatGPT 订阅，不按 API 计费。她自己登录，不读取 Codex 或其他工具的凭据。

## 怎么说

在 Yuki Desktop 打开模型设置，点“登录 ChatGPT”，在浏览器里同意，再选模型、备用模型和每周上限。

没有桌面端时用命令行：

- 登录：`yuki admin model oauth login`。
- 看状态和本周用量：`yuki admin model oauth status`。
- 退出：`yuki admin model oauth logout`。

## 谁能用

只限超级管理员配置。

## 限制

- 和你自己用的 ChatGPT、Codex 共用同一份额度。
- 每周上限是按她自己的记录算的，不是 OpenAI 的账单，也算不到你在别处的用量。
- 到上限或额度用完时，新请求换到备用模型。没设备用就会报错，所以最好设一个。
- 不收视频和音频，看视频会改成截画面。
- 别人也在用你的 Yuki 时，先读 OpenAI 的条款，自己判断合不合适。
