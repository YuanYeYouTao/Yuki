# 开放群语音与公开回复的边界

2026-12-29，基线 `c6832396`，[#800](https://github.com/YuanYeYouTao/Yuki/issues/800)。这一单有两件事，分别核验每条语音的准备成本、没有呼叫时是否公开报错。

## 前提和最小修改

1. [入站策略](../../../src/yuki/services/policies.py)先按原消息核显式 @、前缀、直接命令、回复 Yuki、文本点名。命中即直接入口。已启用的群在未命中且 `require_mention=false` 时才走 `group_open`。只在转写里听见名字不改变原触发决定。
2. [入站处理器](../../../src/yuki/services/processor.py)把开放群非直接输入记到原事件后，先准备语音，再尝试原工作与等待，最后按自动回复开关、语义资格和去抖选择新的 Main。[原输入合同](../../architecture/main-agent-runtime.md#输入发布与恢复)要求合并窗口里的前条语音仍可读。[参与开关](../../architecture/semantic-participation.md)只管理新机会。原事件的转写还进入[历史检索](../../../src/yuki/persistence/history_search.py)和[记忆自省](../../../src/yuki/memory/self_reflection/repository.py)。不能把未选入本次 Main 等同于没有后续消费者。
3. 基线的被动准备在纯语音全部失败时直接发送 ASR 故障文案，早于原工作归属和新机会判断。删掉这次发送，保留原事件、内部 ASR 失败类别和终止本次不可用输入的行为。明确呼叫、直接问题交付、文字或其他媒体仍可用、部分转写、原等待获准发布等沿原路径。
4. 本次不按文本、说话人、时长或猜测的购买概率优化，不给群聊加额度，不丢弃前条语音。无匹配且要求提及的被动消息维持原先按需准备。开放群的原语音准备仍可能调用供应商，若要改变，应先明确检索、记忆和接话对未转写原件的取舍。

## 先列失败

| 场景 | 会推翻改动的结果 |
| --- | --- |
| 未呼叫的开放群连续三条纯语音，识别未配置、超时、无语音，分别切换 auto_reply 与语义 | 向群发送故障提示或占位回复、未入账、制造普通接纳或模型请求、丢失原错误类别 |
| 明确 @ 或私聊同样失败，实名下原工作等待未取得可用正文 | 直接反馈丢失、失败输入被接为有效正文、取消后出现新发布 |
| 有效语音后立刻来文字，自动回复关闭，旧等待，引用，部分失败 | 原事件无转写、重复购买、转写插到另一人原件、覆盖新的正文、语义开关变成记忆开关 |
| 要求提及的群，没有触发、没有原等待，或者只在语音里听见名字 | 无请求额外购买 ASR、误作直接叫名或触发管理命令 |

使用本地群聊夹具、真实 SQLite 和合成转写回执。保留每项原输入数、实际识别准备次数、真实发送次数、普通接纳和模型请求，按原路径复查交替输入、直接反馈、等待与换代。

## 复核结果

[开放群 E2E](../../../tests/integration/test_open_group_voice_e2e.py)在修改前四种开关组合均失败，每组前三条未呼叫的语音收到三次公开提示，第四条显式呼叫收到一次提示。修改后同组的被动提示降为零，显式提示仍为一次。每组仍有四个原事件、四次语音准备、三种原错误类别、零普通接纳、零模型请求。另一例关闭自动回复，原语音转写仍可读，未调用 Main，未发送。

上述五例和 `test_auto_reply_merge.py`、`test_work_reply_media_e2e.py`、`test_participation_name_call_priority.py`、`test_processor_foreground_exits.py` 共 61 项通过。复跑时检查本地 `test-results/speed/voice-auto-*-semantic-*.json` 与 `voice-observed.json`。此轮另存 `voice-before.json`、`voice-red.txt` 和 `voice-green.txt`。合成回执只证明发送与准备次数，未实测外部服务耗时或计费。#800 中按需降低开放群转写成本的部分仍待评估。

## 复验

合成故障下，自动回复与语义参与两项开关的四种组合各投入 3 条被动语音，旧版每组公开报错 3 次。去掉提前发送后每组 0 次，仍按原事件准备语音。显式呼叫对照与接续、换代等相关 61 项通过。可用 `python -m pytest tests/integration/test_open_group_voice_e2e.py tests/unit/test_auto_reply_merge.py` 复查。ASR 调用次数没有因这项改动而下降。
