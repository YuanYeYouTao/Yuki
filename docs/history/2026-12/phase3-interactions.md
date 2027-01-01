# 当前会话的原生互动 · #1020

基线 e433591c。第一轮按场景核对权限，第二轮按失败点核对回执。先写协议回放，再改运行时。只用离线账号，不对真实用户发送测试动作。

## 从 Diana 和实际网关学到什么

- 参考 [Diana #2201](https://github.com/SuInk/Diana/pull/2201) 和 [#2179](https://github.com/SuInk/Diana/pull/2179)。文字、贴图、对已有消息表态和戳人是不同事实。成功动作以独立结构段入账，保留内部目标和方向。查询历史能复核，不把描述、图片元数据或昵称写成人说过的话。
- [#2042](https://github.com/SuInk/Diana/pull/2042) 与 [#2006](https://github.com/SuInk/Diana/pull/2006) 展示了自动补提及和多次回应的风险。保持已有 send.sticker。固定的 interact 由 Yuki 主动选择，用当前连接列出操作。不从正文识别标签，不要求她回复或补发。
- [#2068](https://github.com/SuInk/Diana/pull/2068) 与 [#2175](https://github.com/SuInk/Diana/pull/2175) 提醒我们保留真实入口和平台确认的边界。复用 Social 原调用键、领取和不确定结算，不尝试第二个等价 API。仅学习取舍，未引入上游实现。
- 实查本机 SnowLuma 2.1.1 的 Action 和通知定义。send_poke 可以指定群和用户，私聊只指定用户。set_msg_emoji_like 仅支持具有真实序号的群消息，使用平台 emoji_id。私聊通知 user_id 是 peer，sender_id 才是发起者。群通知 user_id 是发起者。另核对 [Telegram](https://core.telegram.org/bots/api#setmessagereaction) 及 [飞书](https://open.feishu.cn/document/server-docs/im-v1/message-reaction/create) 的消息表态操作。飞书和 Lark 使用所属应用的消息标识。

## 两轮设计审查

1. 明确当前会话，不按名字或最新路由重定向。私聊指向当前对端。群内 get_members 给出成员原始归属 ID，核对本群观察、当前 Person、平台成员查询和派发时的归属。给消息表态只接受原会话内部事件，经原生引用命名空间取得平台标识。连接、权限不支持时如实返回。检查插件与固定合同。
2. 用撤权、离群、断线、换人、缺少消息号、异会话、超时、明确拒绝和重启找反例。回执锚定独立动作，不制造普通消息号或引用。平台接受不代表用户看到。检查原历史、模型首个结果和再读，未知状态不得重放。入站另测直接被戳、旁观、回流、同秒两次和关闭群。

## 验证入口

`uv run pytest -q tests/integration/test_social_interactions_e2e.py`，产物在 `test-results/interactions/`。实际平台权限、可用表情及对端展示仍由平台决定。

## 实施后反例和复审

- 出站 20 例中的首次失败包含未知工具和成员目录缺失账号归属。改后在平台适配器上依次验证 QQ 私聊、群聊和群消息表态成功、明确拒绝、确认未知，断开账号并重建回执仓库后复读，不再次执行。覆盖切换连接、成员已离群、探针期间撤权、关闭群、跨会话消息和参数错误。Telegram 和飞书按模拟 HTTP 核原请求。Lark 共用飞书适配器，未连接真实平台。
- 入站 `tests/integration/test_onebot_interactions_e2e.py` 8 个场景改前失败，改后用 NoneBot 解码、原接纳与真实账本验证。私聊由用户主动发起，群内明确被戳时给一次决策机会。相同秒到两次产生两个内部键，重复处理同一收件每次只记一次。群内旁观仅保留互动，自己动作回流和关闭群均不触发。用户触发后明示调用才有回戳。
- 复审发现原人物已停用后显式合并给可用人物时，旧来源资格不能决定当前收件资格。现按当前收件者核对，保留动作发生时的归属 ID。配对客户端复现空白行后，事件增加只含动作、目标事件和表情的可选投影。原始平台号和说明不放到客户端动作里。
- 互动入账后，飞书用例复现同一请求先出现成功回执，紧接着以用户增量再次看到自己的动作。回执现在带动作和原始事件，和原有发送共用已观察事件集合，下一轮历史仍保留原事实。只有模型再次明确选择才能发起新操作。以上额外两项与首批用例共 30 项均通过，产物同目录。端到端覆盖离线协议和平台受理，不证明真实对端已看见。

## 原通知授权复查

在 `c51df6a2` 上，已获准的插件私聊通知列出戳一戳，执行时却失去原通知事件并被拒绝，同轮普通发送成功。补查三种失败场景。私聊用对端权限代替发布来源或发错入口，群通知没有个人主体而无法在获准群互动，确认群成员期间撤销通知授权后仍派发。沿真实发布、后台入口、工具调用和 Social 领取回放。只复用发通知时的原始事件和当前授权，不能伪造来信、放宽领取或把群操作改为私聊。

三例改前均复现。改后私聊和群通知各只派发一次，互动事件的 `caused_by_event_id` 均指向原通知，原会话不变。平台返回已在群内的同时撤权，未派发，原 Work 按既有来源失效规则停止。证据见 `test-results/work-authority-920.json` 的 `notification interaction` 三项。复跑 `.venv/bin/python -m pytest -q tests/integration/test_{work_authority_e2e,plugin_private_contacts,social_interactions_e2e,onebot_interactions_e2e}.py`，72 项通过。
