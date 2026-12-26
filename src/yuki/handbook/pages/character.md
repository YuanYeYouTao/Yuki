---
name: character
kind: feature
summary: 名字和性格：给她改名、换性格、换头像，记忆不受影响。
keywords: 改名, 换名字, 人设, 性格, 人格, 角色, 头像, soul, 提示词, 语气, 扮演, 换个性格, persona, character
---
## 做什么

她的名字、简介、头像和性格都能改。性格是一个文本文件，写成什么样她就是什么样。改了以后，记忆、人物关系和任务都还在。

## 怎么说

- “你能不能改个名字？”超级管理员直接说，或在 Yuki Desktop 的角色页改。
- 只想让她对你换个语气，不用改性格，说一声就行，见[偏好](preferences.md)。

## 在哪里改

- 聊天里用 `/ai admin character show` 看名字和简介，用 `/ai admin character name <新名字>` 改名、`/ai admin character bio <简介>` 改简介。
- 在私聊里用 `/ai admin character soul` 看性格全文，再用 `/ai admin character soul set <全文>` 完整替换。保留原文，方便需要时写回。
- Yuki Desktop：名字、简介、头像、性格全文。
- 部署目录：编辑 `character/SOUL.md`，再运行 `yuki admin character soul reload`。
- 命令行：`yuki admin character show`、`yuki admin character update --revision <版本号> --display-name <名字>`（版本号在 show 里）、`yuki admin character soul set <文件>`。

性格文件里写 `{{name}}`，会自动换成当前的名字。

## 谁能用

所有人都能看名字和简介。修改角色和查看性格全文只限超级管理员。

## 限制

- 改动从下一次说话开始生效，已经在进行的那次不变。
- 她的名字和别名会影响群里怎么叫她才算数。别名在部署目录的 `.env` 里用 `BOT_ALIASES` 设，重启后生效。
- 性格文件只管说话方式和性格。权限、工具和安全规则不受它影响。
