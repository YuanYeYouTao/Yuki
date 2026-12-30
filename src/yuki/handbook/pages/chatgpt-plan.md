---
name: chatgpt-plan
kind: feature
summary: 用 ChatGPT 订阅聊天，登录、选模型、改思考程度和管理每周额度。
keywords: 订阅切换账户, 订阅计费周, 订阅费率, 订阅重置时间, chatgpt, 订阅, 订阅模型, 订阅思考程度, plus, pro, 不用 api key, 登录 chatgpt, 额度, 额度用完, 周上限, oauth, gpt 订阅, codex 额度
---
## 做什么

主对话可以走 ChatGPT 订阅，不按 API 计费。她自己登录，不读取 Codex 或其他工具的凭据。

## 怎么说

在 Yuki Desktop 打开模型设置，点“登录 ChatGPT”，在浏览器里同意，再选模型、备用模型和每周上限。

没有桌面端时用命令行：

- 登录：`yuki admin model oauth login`。
- 看状态和本周用量：`yuki admin model oauth status`。
- 退出：`yuki admin model oauth logout`。

## 怎么切换订阅账户和调整计费周

超级管理员在私聊中操作。先在桌面端或命令行登录，不要在聊天里发送登录链接和令牌。

- `/ai admin model plan` 看账户名、登录状态、订阅配置和费率。登录后可用 `/ai admin model provider plan subscription <型号> <账户>` 创建第一份订阅配置，再用 `/ai admin model use plan` 试连并切换。
- `/ai admin model bind plan <账户>` 将 plan 改用另一个已登录账户。改聊天主备前会先试连。原账户的历史用量仍记在原处。
- `/ai admin model account main wed 13:15 Asia/Shanghai` 把 main 的本地计费周设为每周三上海时间 13:15 开始。时区单独填写，周几用 mon 到 sun。此操作只改变本地统计周期，不改变服务商的重置时间。
- `/ai admin model rates plan 25 1.25 125` 分别填每百万输入、缓存输入、输出 token 对应的 credits。示例数字只展示写法。末尾附上新型号即可同时换型号和费率。用 `/ai admin model rates plan auto` 恢复已知型号的预设费率。用 `/ai admin model limit main 1000` 设置账户的每周上限，none 取消上限。

## ChatGPT 订阅怎么改思考程度

先用 `/ai admin model list` 找到订阅的配置名，再用 `/ai admin model effort <配置名> low` 调低思考档位。开关关闭时只会保存档位，用 `/ai admin model thinking <配置名> on` 恢复。其余档位和开关的区别见[模型](models.md)。

想换订阅型号，用 `/ai admin model discover <配置名>` 查这个账号列出的模型，再用 `/ai admin model add <新配置名> <配置名> <模型ID>` 添加。多个配置绑定同一订阅账号时，合计本地用量。若设了每周上限，新型号必须有对应的额度费率才能保存。没设上限时可以添加未知费率的型号，这类请求无法计入额度估算。

## 谁能用

只限超级管理员配置。

## 限制

- 实际限制取决于登录的账户、工作区和应用。Yuki 的订阅通过 `/ai admin model plan` 返回的 ChatGPT 用量页核对。本人电脑上的 [Codex 额度](coding-agents.md)单独查询，两处可能用不同的账户或限额。
- 每周上限用她自己的记录估算，不含别处的用量。新请求按当时的账户和费率计入，改删模型配置也保留。缺少这些信息的旧记录仍按当前同名配置估算。
- 到上限或额度用完时，新请求换到备用模型。没设备用就会报错，所以最好设一个。
- 不收视频和音频，看视频会改成截画面。
- 别人也在用你的 Yuki 时，先读 OpenAI 的条款，自己判断合不合适。
