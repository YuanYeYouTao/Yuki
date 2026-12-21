# S3 追加：context_note 两条读取路径

2026-12-15，基线 `3fa9ef630536215b240b1eedaece59630827e3ec`。只看同一 Work、同一授权视角下，运行时已主动隐藏的旧笔记能否经 `get_tasks(id)` 读出。私聊与群聊切换、账号转给新人的群 Work、终态接续由其他切片负责，这里不重复。

## 两条路径实际核什么

| 条件 | 自动装配 `visible_context_note`（[work_context_note.py:140](../../../../../src/yuki/runtime/work_context_note.py#L140)） | 显式 `get_tasks(id)` 进度（[work_queries.py:193–270](../../../../../src/yuki/runtime/work_queries.py#L193-L270)） |
|---|---|---|
| 会话与 generation | 笔记访问记录与当前访问一致，且会话当前 generation 一致 | Work 与租约同会话同代，且会话当前 generation 等于租约 |
| 主体 | principal_kind 一致；原来源与写入时主体均与当前主体同人 | 来源范围字段一致，人物按同人族匹配 |
| read_scope（memory 范围、plugin_id、delegation_id） | 整串比对 | 只比对来源中的 plugin_id、delegation_id，不比对 memory 范围 |
| 隐私代次 | 笔记与访问记录里的 privacy_generation 都须等于当前值 | **不核** |
| 结果 | 不符时为 null | 获权后原样返回 checkpoint 中的 payload |

`privacy_generation` 只在人物遗忘时整库加一（[people_repository.py:1688–1695](../../../../../src/yuki/persistence/people_repository.py#L1688-L1695)）。遗忘只对受影响会话执行 `purge_scope` 并推进 generation（[people_repository.py:1299–1308](../../../../../src/yuki/persistence/people_repository.py#L1299-L1308)）。受影响会话包括被遗忘者的私聊、其发言或被提及的会话，以及效果回执复制了其事件的会话。其他会话的 Work、checkpoint 和笔记原样保留。现行合同要求“隐私清退仍按原依赖和隐私代次使旧来源失效”（[main-agent-runtime.md:415](../../../../architecture/main-agent-runtime.md)）。

## 先列失败情况（写测试前）

1. **N1 隐私代次变化，会话未受影响。** 遗忘另一个与本会话无关的人后，同一 Work 下次唤醒，自动装配的 `context_note` 应为 null。同一激活里调用 `get_tasks(id)`，如果仍返回旧笔记，就算两条路径不一致。旧笔记还会被写进新的 `get_tasks` 回执，并在下一次唤醒时可能作为未观察工具轮再次出现。
2. **N2 对照：无变化。** 自动装配与 `get_tasks(id)` 都应给出同一份笔记。任一方缺失说明夹具错误，不能据此下结论。
3. **N3 隐私代次变化，会话受影响（群）。** 被遗忘者曾在该群发言。Work、效果、等待都应被清除，会话 generation 加一。本人随后在群里调用 `get_tasks(id)` 应得到 `work_not_found_or_not_authorized`。若还能读到笔记，算缺陷。
4. **N4 会话 generation 变化（`/ai new` 的同一转换）。** 新 generation 下本人调用 `get_tasks(id)`，应得到 `progress_available=false`，且不带笔记。若带出笔记，算缺陷。
5. **不测、只做静态核对的项。**
   - **移动。** 不改 `runtime_work.conversation_id`（[work_moves.py:176–188](../../../../../src/yuki/runtime/work_moves.py#L176-L188)），两条路径仍按原会话核对。
   - **人物合并。** 两边都按同人族判断，仓库里没有撤销合并的写入口。
   - **解绑与转号。** 新账号的读取者是另一 Person，两边都拒绝。属于他人切片。
   - **插件 memory 授权变化。** 只改 read_scope 的 memory 部分，可能让两边不一致。插件主轮次夹具较重，本轮未实测，不列为缺陷。
6. **夹具约束。** 只用真实入站、真实 `manage_task(update, note)` 写入、真实遗忘 `delete_person_id`、真实 generation 转换函数，不用 SQL 直接改状态。不发起付费调用。产物不含 Person、事件 ID、UUID、时间戳或正文，只含标记命中情况和计数。

## 实测结果

9 项全部通过，数据见 [results.json](results.json)。只用 Chat Completions 一种协议，因为访问判断与协议无关。私聊和群聊结果相同。

| 情形 | 自动装配笔记 | 同一请求的未观察工具轮 | `get_tasks(id)` | 上游清理 |
|---|---|---|---|---|
| N2 无变化 | 有 | 原 `manage_task` 参数含笔记 | 有 | 无 |
| N1 遗忘无关人物 | **null** | **原参数仍含笔记** | **仍返回旧笔记**，并写入新回执 | 本会话未受影响，Work、checkpoint、效果保留 |
| N1b 同批 `get_tasks`+`wait` | 两次唤醒均为 null | 下一次唤醒的未观察轮是这次 `get_tasks`，**结果含旧笔记** | 同 N1 | 同 N1 |
| N3 遗忘本群发言者 | 无 Work | 无 | `work_not_found_or_not_authorized` | Work、效果、等待整体清除，generation 加一 |
| N4 `/ai new` 转换 | 新代不装配旧 Work | 无 | `progress_available=false`，无笔记 | 旧 Work 保留在旧代 |

**已证实的缺陷（一致性）**　N1 和 N1b 中，同一 Work、同一主体、同一会话和 generation 下，自动装配因 `privacy_generation` 变化把笔记置为 null，另外两条路径却仍给出同一份正文。一条是同一请求里的未观察工具轮，另一条是 `get_tasks(id)`。后者还把正文写进新的效果回执，下次唤醒再随未观察轮出现。隐私代次是全库计数，所以遗忘任何人之后，所有未受影响会话里的运行中 Work 都会永久失去自动装配的笔记，直到模型重写。

**未证实的部分**　本组没有证明私有资料真的泄漏了。受影响会话由 `purge_scope` 整体清除（N3），未受影响会话的回执、未观察轮和外发正文本来都保留。笔记正文能否含有被遗忘者的资料，又没有任何来源记录，取决于模型是否抄写了没有回执的提示内容，例如常驻记忆。脚本模型证明不了这一点。

**其余变更没有发现差异**　generation 变化（N4）和会话受影响的遗忘（N3）下，两条路径都不再给出笔记。移动、合并、解绑只做了静态核对，见上文第 5 条。插件 memory 授权变化未实测。

## 复审结论

[读取授权](../../../../architecture/tool-results.md#L172-L180)要求核对实际读取范围和隐私代次。受影响的会话会清退整个 Work，保留的 Work 仍须在新读笔记时核权。因而保留自动装配和写入时的检查。新查询应复用读取判断，只省略已经不可见的笔记，保留其余获准进度。原调用参数和已经提交的回执仍是当时的事实。不能用今天的授权改写它们。

原检查没有重现跨人泄漏。单独降低插件授权后同一 Work 还能否查询、笔记里的引用能否重新打开，仍需其他证据。

## 复现

在[隔离基线](../README.md#复现)的仓库根执行。产物写到 `test-results/os-note-access/cases/`，每个情形一个 JSON 文件，只含布尔值与计数，独立复跑 9 项，逐例产物与保留的首组完整字段一致。[汇总](results.json)按情形合并相同的私聊和群聊结果。

```sh
cp docs/history/experiments/agent-os-2026-12-15/note-access/probe_note_access.py tests/integration/test_research_note_access.py
python -B -m pytest tests/integration/test_research_note_access.py -q -s \
  --basetemp=test-results/os-note-access/tmp
```
