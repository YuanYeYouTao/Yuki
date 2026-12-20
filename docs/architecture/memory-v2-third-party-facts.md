# 第三方人物事实与隐私边界

先区分来源事件的作者与事实所描述的人。两者归属不同人物时，保留真实作者、内部事件 ID 和目标人物，authority 记为 `third_party`。同人归并按当前人物族判断，保留原事件的归属。[按需读取](memory-v2.md#历史共同群读取)和[写入](memory-change.md)分别核验。

| 写入入口 | 目标与来源 |
|---|---|
| 实时提取、历史重建 | 由 [SubjectResolver](../../src/yuki/memory/subjects.py) 按该事件提供的候选解析人物。[MemoryClaimValidator](../../src/yuki/memory/validation.py) 对第三方只接受 `person_group`。重建候选依 [selection](memory-v2-rebuild.md#安全处理链) 的来源模式提供。 |
| 真人触发的 Main 工具 | [`save_memory`](../../src/yuki/services/agent_tools.py) 直接接收人物内部 ID，单给人物目标为 `person`，另给 `group` 才为 `person_group`。写入调用者本人在当前会话的原消息作证。[变更服务](../../src/yuki/memory/mutation/service.py) 核对目标、来源和操作权限，不复用提取器的第三方范围限制。 |
| SELF 自主轮 | 只能写 SELF 并核对原执行的工具回执。提议交流的对象不授予写入其人物事实的权限。 |

因此，不能假定所有第三方事实都限制在当前群。人物事实可经历史共同群授权按需读取，证据摘录另按[证据可见范围](memory-v2-retrieval.md#按编号读取的证据)过滤。常驻人物条目、画像与经历目录排除第三方报告。

独立创建保留多个事实，不按来源等级改写置信度或自动争议化。本人后续发言不会自动替换旧事实。更正按指定 fact ID 创建新版本。

到期只根据事实明确的 valid_until；来源和年龄不构成自动失效判据。显式失效、隐私删除和已有外键流程仍执行真实授权，保留来源审计。
