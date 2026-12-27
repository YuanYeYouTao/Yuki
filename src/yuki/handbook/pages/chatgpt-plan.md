---
name: chatgpt-plan
kind: feature
summary: 用 ChatGPT 订阅聊天，登录、选模型、改思考程度和管理每周额度。
keywords: chatgpt, 订阅, 订阅模型, 订阅思考程度, plus, pro, 不用 api key, 登录 chatgpt, 额度, 额度用完, 周上限, oauth, gpt 订阅, codex 额度
---
## 做什么

主对话可以走 ChatGPT 订阅，不按 API 计费。她自己登录，不读取 Codex 或其他工具的凭据。

## 怎么说

在 Yuki Desktop 打开模型设置，点“登录 ChatGPT”，在浏览器里同意，再选模型、备用模型和每周上限。

没有桌面端时用命令行：

- 登录：`yuki admin model oauth login`。
- 看状态和本周用量：`yuki admin model oauth status`。
- 退出：`yuki admin model oauth logout`。

## ChatGPT 订阅怎么改思考程度

先用 `/ai admin model list` 找到订阅的配置名，再用 `/ai admin model effort <配置名> low` 调低思考档位。开关关闭时只会保存档位，用 `/ai admin model thinking <配置名> on` 恢复。其余档位和开关的区别见[模型](models.md)。

想换订阅型号，用 `/ai admin model discover <配置名>` 查这个账号列出的模型，再用 `/ai admin model add <新配置名> <配置名> <模型ID>` 添加。多个配置共用同一个订阅账号的额度。若设了每周上限，新型号必须有对应的额度费率才能保存。没设上限时可以添加未知费率的型号，这类请求无法计入额度估算。

## 谁能用

只限超级管理员配置。

## 限制

- 和你自己用的 ChatGPT、Codex 共用同一份额度。
- 每周上限用她自己的记录估算，不含别处的用量。新请求按当时的账户和费率计入，改删模型配置也保留。缺少这些信息的旧记录仍按当前同名配置估算。
- 到上限或额度用完时，新请求换到备用模型。没设备用就会报错，所以最好设一个。
- 不收视频和音频，看视频会改成截画面。
- 别人也在用你的 Yuki 时，先读 OpenAI 的条款，自己判断合不合适。
