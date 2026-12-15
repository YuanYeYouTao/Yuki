# 接纳、终态与跨会话归属核对

2026-12-15，基线 `3fa9ef630536215b240b1eedaece59630827e3ec`。独立导出后跑了 58 项已有 E2E，全部通过。另有 31 项被选择条件排除。每批各有一次相同的 SQLAlchemy 排序警告，涉及两表的循环外键。详见 [汇总数据](results.json)。

**关键观察**　同一条真实补充指令先查 `get_tasks` 再交回旧任务，四例各有一个根。改成先查 `read_chat`，四例各有两个根。两种做法都只有一条补充输入交给目标。多出来的根拥有前一次读取的回执。仅数 Work 条数无法判断用户给了几项任务。

此处的“未验收”仅限下列既有测试。新增的[终态与隔离探针](../continuation/plan.md)和[笔记读取探针](../note-access/README.md)另有记录。

## S1　何时取得执行归属

以下行号均以本次基线为准。现有代码中，普通用户轮次的 Host 自动接纳与模型显式 `start` 分开。

| 入口 | 已核对的行为 |
|---|---|
| 普通私聊或群内直接委托 | 已启用 Work、存在控制器、当前没有 Work、租约也未指向旧 Work 且未交回其他目标时，扫描本次响应的调用。遇到首段业务调用，派发前先持久化归属。按调用名判断，未要求调用有副作用、有效或成功。只读的 `read_chat` 也会触发。 |
| 纯文字、只发 `send`、仅控制 | 不触发 Host 自动接纳。控制集合为 `get_tasks`、`manage_task`、`start_subtask`、`message_task`、`wait`。显式 `manage_task(start)` 仍能建根，带来源的 `resume` 能把要求交回。已有 Work 的发送仍需按实际执行结算。 |
| 混合调用 | 响应中的 `start` 或 `resume` 排在首段业务之前，先留给控制处理。若控制未接纳，分段执行器会在业务段前重新检查。排在业务之后的控制不会拿走已发生的读取。只含 `send` 与含业务工具的同批响应应分开判断。 |
| 群旁听与开放发言 | 群内还要检查原来源 `direct`。没有定向匹配或命令的 `group_open` 先进入延迟流程。非直接群来源不走上述自动接纳。原有观察等待仍可收到信号，来自原发问对象的精确回复可由原等待消费。已有观察者收到事件与新建根是不同事实。SELF 主动参与有自己的入口。 |

接纳条件见 `src/yuki/services/processor.py:743–749,895–953`、`turn_execution.py:1482–1506`、`agent_runner.py:613–625` 和 `src/yuki/runtime/work_control.py:61–65,1890–1930`。现行合同见 `docs/architecture/main-agent-runtime.md:635`。群内图片只读、开放群及关闭 Work 的对照还见 `test_group_work_attribution_e2e.py:375–453`，本次只审阅该文件，没有重跑另批已执行的 24 项。

| 删减前须保留的事实 | 现行依赖 |
|---|---|
| 谁执行了什么 | `work_repository.py:385–390,452–474` 用租约的 `conversation_id`、`generation`，按 `source_key` 去重，保存 Work ID、`source_json` 中的原主体及内部事件、父项和 checkpoint。`host_execution` 标记接纳路径。工具按 `owner_execution_id`、`effect_key` 配对。目标说明里的 event 文本不能替代来源。 |
| 哪些请求已计量 | `work_control.py:1024–1058,1853–1888` 在未接纳时累计 `requests_started`，首次接纳时将已发生请求写入根预算和 `model_requests`，显式上限落到根。已有归属的请求继续 checkpoint。工具按原键和实际 `charge` 单独累计。此处核的是应用计量。 |
| 中断后如何继续 | `work_control.py:1917–1930` 把建根与已付 `phase=response` 的 journal 放在同一个 writer。`work_session.py:901–924,1091–1128,1147–1203` 按 chain ID、请求序号、调用 ID 生成调用键，保存 transcript、pending、适用的只读结果键与声明、来源和交接元数据。恢复要区分 Host 已接纳与显式 start 所属的响应。 |

**实测边界**　`test_whole_instruction` 固定目标正在等定时器，交叉私聊或群聊、同批或下一轮、两种查询，得到开头的 4 对结果。两项 `test_cold_replay` 在私聊读完、交接前或后中断，重新打开数据库后原读取仍按原键、原所有者保持 accepted，目标各消费一项输入。没有取消接纳做对照，三类事实能否在去掉该根后同时保留仍待验证。

## S2　终态后新要求

- 五种收尾中，内部结论与显式 finish 的非空结果只在获授权的原会话详情首屏可见。空结果、失败、取消没有该结论。群内另一人、私聊、列表、后页均未拿到原群内部结论。查询没有发出消息或改变原 Work。
- 两个完成根分别参与一次合并、两次修订，形成三个独立根，原行和原预算仍在。脚本把所选来源写进新目标，未验证结构化来源关联。只重发原截图不建新根，原件丢失时也没有改发同名新件。另行修订时才明确建根。
- 八项拒绝场景包含 completed、cancelled、其他成员、跨私群、群内片段及旧事件。目标状态未变，新增输入为零。这些都是根交接案例，不能推广为所有子代理都禁止终态续接。
- **未验收**　尚缺把终态、新可信事件、旧调用与预算、重启、重复投递串起来的一条端到端证据。现有脚本已指定目标和动作，不测模型自行消歧，也不测实际扣费。

## S3　跨会话、执行授权与笔记

- 七项个人跨入口测试中，原始身份、模型计量和状态在移动时保留，禁止把群设为目的地。后续每例三次唤醒，目标窗口的无关历史均未进入请求。移动本身没有引起新的模型请求。五种协议均用本地夹具，不代表供应商缓存命中。
- 八个投递时点中，受理前移动走模拟 Telegram。其余七例已有原 QQ 计划，没有 Telegram 补发。六个回复场景中，当前问题的精确引用和显式点名交接进入原任务。普通消息、旧问题、再次移动前的问题和他人回复未进入。该组六例直接构造移动事实，只检验回复归属。
- 三项分段发送中停用 Presence。下一段尚未领取时总尝试一次，已经在途时总尝试两次，后者分别保留成功或不确定回执。重启用后按原键回放未增加发送。这里只测投递许可变化。
- **静态差异待验证**　`work_context_note.py:37–137` 写入时分别核验 goal、当前任务输入、可选的同会话事件、已执行到相应状态的效果、直属子项与可访问制品。`work_session.py:630–646` 通过 `visible_context_note` 核对读取身份、会话世代和隐私世代。`work_queries.py:193–203,267–270` 在核验原本地来源后从 checkpoint 取笔记，`work_control.py:199–205` 投影 payload。两处核对路径不同，不能由此断言存在泄漏。
- **未验收**　尚无本组 E2E 同时核对保存后撤回引用、解除归属或变更授权时，两条读取路径与后续实际工具访问是否都遵守当前可见范围。也没有直接用带私聊笔记与 refs 的请求测试群装配。不能拿移动后的历史隔离、分段停发代替这部分证据。

## 复现

使用仓库已有虚拟环境与本机原生扩展，在仓库根执行。依次运行三批。临时导出内的 `test-results/work-{completion,explicit-handoff,group-observation,rewrite}/` 和 `test-results/work-reply-ownership-e2e.json` 由既有夹具生成。核对 JUnit 计数和 JSON 的根数、输入数、回执、去向与可见性后，只保留无标识汇总。下面的命令在退出时清理本次临时目录。耗时会波动。

```sh
(
  set -eu
  root="$PWD"
  temp=$(mktemp -d /tmp/yuki-ownership.XXXXXX)
  trap 'rm -r "$temp"' EXIT
  git archive 3fa9ef630536215b240b1eedaece59630827e3ec | tar -xf - -C "$temp"
  mkdir -p "$temp/src/yuki/_native"
  cp -R "$root/src/yuki/_native/." "$temp/src/yuki/_native/"
  cd "$temp"
  export PATH="$root/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 YUKI_COMPLETION_DIR=test-results/work-completion
  python -m pytest -q --basetemp="$temp/pytest-tmp" --junitxml="$temp/ownership.xml" \
    tests/integration/test_work_group_observation_e2e.py -k 'not (test_observer_and_direct_request and not (passive or question or delayed))' \
    tests/integration/test_work_completion_lookup_e2e.py::test_only_authorized_first_page_shows_committed_root_text \
    tests/integration/test_work_completion_lookup_e2e.py::test_merge_and_revise_only_selected_originals \
    tests/integration/test_work_completion_lookup_e2e.py::test_resend_uses_exact_snapshot_and_revision_has_a_new_owner \
    tests/integration/test_work_move_e2e.py \
    tests/integration/test_work_move_delivery_e2e.py \
    tests/integration/test_work_reply_ownership_e2e.py::test_moved_private_reply
  python -m pytest -q --basetemp="$temp/handoff-tmp" --junitxml="$temp/handoff.xml" \
    tests/integration/test_work_explicit_handoff_e2e.py::test_whole_instruction \
    tests/integration/test_work_explicit_handoff_e2e.py::test_rejected_input \
    -k 'test_rejected_input or (timer and (get_same or read_same or get_next or read_next))'
  python -m pytest -q --basetemp="$temp/replay-tmp" --junitxml="$temp/replay.xml" \
    tests/integration/test_work_explicit_handoff_e2e.py::test_cold_replay \
    tests/integration/test_work_receipt_wait_e2e.py::test_revoke_between_send_parts
)
```
