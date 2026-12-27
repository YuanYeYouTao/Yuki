# 画图

`draw` 用供应商的图片接口画一张图，或照参考图改图。声明在 [drawing/tools.py](../../src/yuki/drawing/tools.py)，不随配置变化；所有能和 Yuki 说话的人都可以用，没有次数限制。GIF 和 SVG 不在范围内。

配置[百炼工作空间](https://help.aliyun.com/zh/model-studio/qwen-image-generation-and-editing-api-reference)时，沿用该工作空间的兼容接口地址。已有密钥不会为了画图被发到另一个域名。用量报告分供应商累加对方返回的 `usage.cost`，例如 [OpenRouter 的 credits](https://openrouter.ai/docs/cookbook/administration/usage-accounting)。没返回的费用标为未知，不按模型名称推算金额。

## 用哪个连接

[image_routes.py](../../src/yuki/model_runtime/image_routes.py) 每次调用时按当前模型配置决定：

- 没有 `image_generation` 路由：仅从参与自动画图的配置中选择（`image_auto=false` 的排除）。主聊天的连接排第一，其余模型档案按配置文件顺序，然后是已启用的看图、向量、语音连接。后面三种只认预设的服务地址，限同一域名。取第一个能画图的 key，用该供应商预设里的默认画图模型。它失败时不会自己换到另一个 key：那些 key 不是为画图配置的。
- 有路由：按写的 Profile 和 `[fallbacks]` 顺序使用，模型、地址、超时都用 Profile 里的。只有能确定没有画的失败（额度、限流、过载、连不上、没有模型、没开通、没验证、key 不对）才换下一个。只要已报告正用量或费用，就保留原回执并停止切换。内容被拒、结果不明和其他错误也不换。只依据协议状态和结构化拒绝码，数字码按供应商区分。错误文本中的关键词和括号数字不能触发切换。
- ChatGPT 订阅登录不能画图，任何情况下都不会用它。
- 都没有时返回 `no_image_model`，说明要加哪类 key，不发请求。

供应商的请求格式先按预设地址认，再按 `provider` 名称认。生成和编辑都从选定的配置地址拼接接口路径，不把自定义前缀替换为品牌默认路径。认不出的 OpenAI 风格中转和 Vertex 一类 Gemini 协议的地址只在写了路由时使用，只发各家通用的字段。没有 Vertex 的 OAuth 登录，只能用它的 API key 入口和支持该入口的模型。

## 聊天里管理画图

管理工具和 `/ai admin` 共用命令和权限。`model image` 与 `model show` 中的 `image_generation` 读取同一个 [image_status](../../src/yuki/services/commands/model_images.py)。所有人可查，不向供应商发请求。`mode` 区分自动和显式路由，`profile`、`model` 表示不带参考图时当前会先请求的配置和型号。显式路由的 `chain` 保留首选、备用的配置顺序。自动选择只列首选，其他连接没有自动重试资格。改图型号不同时列 `edit_model`。配置使用环境变量提供型号时只显示 `env`。每一跳的 `aspect`、`format` 是配置的默认偏好。已知改图不能选比例或不能指定该格式时，分别标出 `edit_aspect_supported: false` 或 `format_supported: false`。

连接状态 `configured` 表示有 API 密钥，未验证上游是否授权该型号。`without_key` 表示显式选择了没有声明密钥的连接，允许向这种端点发请求。`missing_key` 表示声明的密钥缺失，`subscription` 表示订阅连接，这两种连接不参与请求。全部不可用时说明原因。

超级管理员用 `model add <新配置名> <现有 API 配置名> <模型 ID> image_generation` 创建独立画图配置，保留原连接，使用画图超时，不继承聊天能力和搜索设置。用 `model route image_generation <配置名> [备用配置名…]` 指定顺序，`model edit <配置名> model <模型 ID>` 改型号，`model route image_generation auto` 移除路由和备用顺序。

生图沿用该跳的 `model`，自动选择时用供应商预设型号。改图优先用该配置的 `image_edit_model`，省略时沿用该跳生图型号，使用供应商默认型号且供应商另有改图预设时用后者。设置改图型号不改变服务商、地址、认证、请求形状和参考图数量限制。每次请求的用量与执行记录都写实际请求的型号。

`draw` 的单次 `aspect`、`format` 分别优先于每一跳的 `image_aspect`、`image_format`，再由供应商协议决定可发送的参数。支持的值与固定工具声明共用。配置级偏好在显式和自动选择时都适用。超级管理员用 `model edit <配置名> <参数> <值>` 设置，用 `model unset <配置名> <参数>` 清除，可按回执撤回。这三个画图参数不参与聊天请求的续跑指纹。

聊天在一轮内保留原模型。新的 `draw` 读取当时生效的画图配置，所以同一轮里改完就能画。已经开始的请求持有原来的连接和备用顺序。重放按原执行记录读取结果。见[聊天与画图联调](../../tests/integration/test_yuki_image_model_e2e.py)，测试证据保存在 `test-results/draw-e2e/chat-image-*.json`。[画图默认值测试](../../tests/integration/test_yuki_image_defaults_e2e.py)用本地 HTTP 服务验证保存与撤回、自动选择、单次覆盖和在途请求切到原备用，产物为 `test-results/draw-e2e/defaults-*.json`。

## 各供应商的差别

差别全部写在[供应商预设](../../src/yuki/model_runtime/provider_presets.py)的 `ImageDefaults`：默认模型、改图路径、参考图字段和张数、画面比例的写法、可选格式、固定字段。只发该供应商文档写明的字段。只有默认模型才支持的字段放在 `model_fields`，换模型时不发。

请求有两种形状：OpenAI 风格的 Images JSON（Azure 改图用表单上传），和 Gemini 的 `generateContent`。`tests/integration/test_draw_providers_e2e.py` 按供应商固定完整请求体和错误的归类，结果写到 `test-results/draw-e2e/provider-requests.json` 与 `provider-errors.json`。

## 一次调用只付一次钱

1. 先做不花钱的检查：有没有能画的连接、参考图张数、每张参考图能否读取和有没有权限、工作区能否写入。任何一项不过就结束，不记录也不付费。
2. 再写一条 `sandbox_task_runs` 记录，`run_id` 由调用的 request_id 算出。同一次调用重放时只读原记录。
3. 然后发请求，不在数据库事务里等待，客户端不自动重试。
4. 约 30 秒内画完就直接返回图片，否则返回 `id`。之后和长命令一样用 `wait(for=[{run: id}])` 等，用 `read_command` 取。画图不能中途停止，`control_command` 会说明这一点。

发出后断线、超时，或进程在途中重启，记为 `draw_outcome_unknown`：可能已经画了并计费，不会自动重画。任务在画图途中被取消时，图照样存下并计入用量，但不会发送。

## 参考图和提示

参考图用与 `view_file` 相同的 path、artifact_id 或 event_id 加 attachment 指定，按给出的顺序编号，每张附上模型写的说明（`what`）。发出前沿用聊天图片的预处理转成 JPEG（`VISION_*` 尺寸设置，默认长边最多 4096），GIF 取第一帧。发给画图服务的只有编号、说明、提示词和图片，程序不附加账号、群号、内部 ID 或路径。

## 结果

图片按字节识别格式，存到 `/workspace/drawings/`，并作为图片附在工具结果里。发送由 Yuki 自己用 `send` 完成。供应商给的是地址时立刻下载；下载或保存失败会说明图已经画好并计费。一次返回多张而有的失败时，保留成功的并说明少了几张。水印沿供应商默认。

## 用量

每次请求在 `model_invocations` 记一行，`task` 为 `image_generation`，记录 Profile、供应商、模型、token、已报告费用和错误类别，不带提示词。即使服务商拒绝请求或没返回图片，仍保留它报告的用量和费用。没给总 token 数时，用量标为不全。

同一次画图用原 `run_id` 作为 `request_chain_id` 串起各跳。显式路由还记录当时的 `route_head_id`，供看门狗核对最近成功的连接。`yuki model stats` 和用量接口包含画图请求。`/ai admin usage` 还显示转到备用的次数和供应商报告的画图费用。
