---
name: models
kind: feature
summary: 私聊给一把 API key 自动接入，查模型和密钥状态，调整思考档位、切换主模型和备用模型。
keywords: 模型参数, 恢复模型默认值, 模型协议, 模型能力, 新增供应商, 模型, 模型列表, 新增模型, 模型 ID, 已有连接, 编辑模型, 删除模型, 思考档位, 思考程度, 推理强度, 关闭思考, effort, 换模型, 用什么模型, api key, 密钥, 供应商, 备用模型, 切换模型, deepseek, gemini, claude, openai, gpt, 千问, 本地模型, ollama, model, fallback, global.llm_concurrency, API key 填哪里, 换成另一个模型, 自动接入, 自己配置, 丢一把 key, 补充供应商地址, 暂存的密钥
---
## 做什么

她本身不带模型，用的是部署者配置的连接。可以给不同用途选不同模型：聊天、自省、夜间整理、插件会话、[画图](drawing.md)。每个用途还能排几个备用，前面的用不了就换下一个。

看图、看视频、听语音、联网搜索，先看主模型和同一把密钥能不能做。

## 怎么说

- “你现在用什么模型？思考开了几档？”用 `/ai admin model show` 看各用途和备用顺序，用 `/ai admin model list` 看已有配置。两条命令都列出思考开关和档位，来自环境变量的值不显示。
- “换成另一个模型。”超级管理员直接说，她来换。
- “帮我看看哪些模型还没填密钥。”超级管理员可以私聊问她。普通消息里不要写密钥。
- 看用量，见[用量](usage.md)。

## 怎么查看模型参数和恢复默认值

- `/ai admin model inspect main` 查看运行中 main 的协议、模型能力、输入输出上限、上下文窗口、超时和实际采用的协议选项。环境变量只显示 env。
- `/ai admin model options main` 列出协议支持的可调项。edit 是可编辑参数，unset 是能清除覆盖的参数。上游型号是否支持需要实际调用确认。
- `/ai admin model edit main max_input_tokens 80000` 设置输入上限。用 `/ai admin model edit main context_window_tokens 96000` 设置总窗口，用 `/ai admin model edit main max_output_tokens_limit 8192` 设置输出上限。用 `/ai admin model unset main max_input_tokens` 清除单项限制。
- `/ai admin model edit main capabilities tools,structured_output,image_input` 替换整组能力声明，用英文逗号分隔。请按型号的实际能力填写。用 `/ai admin model edit main structured_output_mode json_schema` 改为 JSON Schema。其他选项见 `/ai admin model options main`。
- `/ai admin model edit fast protocol responses` 改协议。端点和凭据保持原样，旧协议专用选项可先用 unset 清除。修改当前聊天主备型号或协议会带工具试连，可能收费，失败不保存。

## 怎么让 Yuki 用一把 API key 自动接入新模型

只给一把密钥也能让 Yuki 自己配置。超级管理员本人私聊发 `/ai secret auto <密钥>`。知道服务商时，可以直接发 `/ai secret auto <供应商或基础地址> [型号] <密钥>`。自填地址用可信的 OpenAI 兼容 API 基础地址。试连会向对应服务商发真实请求，可能收费。

她会先找能用的聊天型号。如果还需要服务商或型号，按提示用 `/ai secret use` 补充，不用重发密钥。只想接入[记忆向量](memory-admin.md)服务时，请用 `/ai secret embedding`。

部分有明确前缀的密钥可以单独发一整条。建议始终用专用命令，普通消息无法保证识别。程序会隐藏已识别的密钥，模型和工具都看不到原值。聊天平台可能保留原消息，请及时撤回。

## 怎么补充供应商地址或取消暂存的密钥

不用再发密钥。请由提交密钥的超级管理员在同一私聊回答。

- 分不清服务商时，回复 `/ai secret use <供应商或基础地址>`，例如 `/ai secret use qwen`。知道型号也可以一起填，用 `/ai secret use <供应商或基础地址> <型号>`。
- 服务商已确定、查不到可用型号时，只需回复 `/ai secret use <型号>`。这时不能改用其他服务地址。

等待补充的密钥只在内存中暂存 10 分钟。私聊发 `/ai secret cancel` 可取消。换一把密钥、超时或重启后，原来暂存的密钥也会失效。

## 自动接入会换掉我的主模型吗

不会。试连通过后会新增模型配置，保留主聊天、画图、夜间整理和自省已指定的模型。尚未配置的[记忆向量](memory-admin.md)和[语音转写](voice-messages.md)会在试连成功后补上，已有连接即使停用也会保留。[画图](drawing.md)沿用原来的自动选择规则，接入时不会试画。

用 `/ai admin model list` 查配置名，`/ai admin model connection show` 看独立连接。向量和语音连接重启后生效。想把新模型用于聊天或记忆整理，再告诉她要换哪一项。

## 怎么新增供应商

超级管理员私聊用 `/ai admin model provider` 看供应商预设。服务器已有预设密钥时，用 `/ai admin model provider fast openai <模型ID>` 建配置，沿用预设地址和默认密钥名。首次接入可以在下面的私聊命令中同时填写密钥。使用自己的兼容接口时，用 `/ai admin model provider local custom <模型ID> chat_completions <接口地址>`，地址里不能放认证信息。这条连接初始不带密钥。需要认证时可以私聊填入。新增不切换聊天。

## 怎么查密钥状态、私聊换模型的 API key

超级管理员本人在聊天平台私聊发 `/ai admin model keys`，也可以让她用 `yuki("model keys")` 查配置名和填写方法。已保存表示有保存的密钥，仅引用表示配置指向一个名字，值可能来自服务器环境。未设置表示没有引用，订阅走账户登录。查询不显示原值，也不向服务商验证。

已有可用连接时，直接让她复用连接、选型号和安排用途，无须再发密钥。要填新值，请本人在私聊里单独发对应命令，替换尖括号里的内容。

- `/ai secret provider <新配置名> <供应商> <模型ID> <密钥>` 用供应商预设新建配置并保存密钥，不会覆盖同名配置，也不会切换聊天模型。
- `/ai secret model <配置名> <密钥>` 给已有 API 配置填密钥，包括[画图](drawing.md)、夜间整理和自省用的配置。比如刚建的 fast 就填 fast。
- `/ai secret connection <embedding|vision|asr|search> <密钥>` 给已有独立连接换密钥。四选一，依次是记忆向量、识图、语音识别和 Tavily 搜索。
- `/ai secret semantic <连接名> <密钥>` 给已有的[语义接话](group-participation.md)连接换密钥。
- `/ai secret embedding <基础地址> <模型名> <维度> <密钥>` 一次新建 OpenAI 兼容的[记忆向量连接](memory-admin.md)。已有连接不会被覆盖。

只改点名的配置。其他配置即使原先共用一把密钥也不变。多个用途指向同一配置时，都会用到新密钥。是否需要重启看回执。

程序直接处理这些命令，写入记录前隐藏内容，密钥不会交给模型。聊天平台可能保留原消息，请及时撤回。不要把密钥放进普通对话、群聊或管理工具参数。也可以在 Yuki Desktop 的模型设置或服务器命令行填写。

## 怎么调整模型思考档位

API 和 [ChatGPT 订阅](chatgpt-plan.md) 用同一套命令。省略配置名时改聊天主模型。多个用途共用一个配置时都会受影响。

- “把主模型的思考程度调高。”发 `/ai admin model effort high`。也能点名某个配置，例如 `/ai admin model effort fast low`。
- 可选 none、minimal、low、medium、high、xhigh、max。每个型号支持的档位不同。model list 中 env 表示由环境变量提供，设定档位后改用你填的值。
- 查看模型列表中的思考控制方式。effort 按档位，switch 只发开关，builtin 由上游控制。budget 按推理 token 数控制，用 `/ai admin model edit fast thinking_budget_tokens 8192` 改预算，改档位不会折算成预算。
- `/ai admin model thinking [配置名] off` 让 Yuki 省略思考参数，实际是否思考由服务商决定。关闭时调档只保存选择，用 `/ai admin model thinking [配置名] on` 重新开启。模型支持时，开启后用 `/ai admin model effort [配置名] none` 明确请求不思考。

- 要换思考控制方式，先查该配置的 options。支持预算的 Gemini 或 Claude 接口可用 `/ai admin model edit fast reasoning budget`，支持开关和预算的兼容接口用 `/ai admin model edit fast reasoning enable_thinking`。再按上面的命令调整预算。用 `/ai admin model unset fast reasoning` 恢复供应商默认方式。

## 怎么用已有连接新增模型

配置名是 Yuki 里给一组设置起的名字，模型 ID 是服务商给的型号。例如已有配置名叫 main，想再加一个叫 fast 的配置。

1. `/ai admin model discover main [页码]` 查这条连接的模型列表。服务商列出来的型号还要试连才能知道能否使用。查不到列表时也可以自己填模型 ID。
2. `/ai admin model add fast main <模型ID>` 沿用 main 的 API 连接或订阅及参数。新配置不会自动接管聊天。想让同一型号用两个思考档位，填相同的模型 ID，再单独调整 fast。
3. `/ai admin model edit fast model <模型ID>` 修改型号。改的是当前聊天主模型或备用模型时，保存前会带工具试连，可能收费，失败就不改。部分协议不发送温度参数。其他可改参数见 `/ai admin help model edit`。
4. 用 `/ai admin model test fast` 试连，或直接用 `/ai admin model use fast` 试连并切换。

新增、编辑、调档或改开关后，可按回执用 `/ai admin undo` 撤回。删除配置前先从各用途、备用和搜索连接中移除，再发 `/ai admin model delete <配置名>`，核对后另发确认消息。配置有变化时要重新确认。删除不可撤回，密钥和订阅登录会保留。

## 在聊天里换

1. `/ai admin model use <模型配置名>`：换主模型，只能选已经配置好的。她先带着工具真的请求一次，不通就不改。原来的主模型自动排到备用第一位，接口不同接不上的，她会说明。
2. `/ai admin model fallback <模型配置名…>`：排备用顺序。
3. `/ai admin model test <模型配置名>`：只试一下，不改，有一点费用。
4. `/ai admin model rollback`：换回去。模型全都用不了时，直接发这条命令也有效。

切换后新任务用新模型。已经开始的任务会沿用原来的主模型和备用顺序，等待或重启后也一样。原连接被删改时，不能保证沿用原模型。主模型明确未受理时，备用可以接手。看门狗会报告最近一次成功是否走了备用。

## 其他用途和订阅

- `/ai admin model route memory_dream <模型配置名> [备用配置名…]` 只改夜间整理，不发测试请求。也能改自省和插件会话，用途名称见上面的查询结果。
- 用 `/ai admin model image` 查看当前画图连接和备用顺序。`/ai admin model add paint <已有API配置名> <模型ID> image_generation` 建立有独立超时的画图配置，只能用 API。用 `/ai admin model route image_generation paint` 选中它，或用 `/ai admin model route image_generation auto` 恢复自动选择。
- `/ai admin model route search <模型配置名>` 给当前聊天模型选择联网搜索连接，写 auto 恢复自动选择。
- `/ai admin model route embedding <模型名>` 修改已启用的向量连接使用的模型。看图和语音识别分别用 vision 和 asr，地址和密钥保持原样。重启后生效。
- `/ai admin model plan` 查看订阅的本周用量估算和上限。管理员私聊时还会看到账户名，可用 `/ai admin model limit <账户> <额度>` 修改上限，写 none 取消上限。

## 支持哪些

支持 Chat Completions、Responses、Claude Messages 和 Gemini 四种协议。有现成预设的服务商包括 OpenAI、DeepSeek、阿里云百炼、Kimi、智谱、豆包、MiniMax、OpenRouter、硅基流动、Together、Groq、Mistral、xAI、Azure、Claude、Gemini，以及本机的 Ollama 和 LM Studio。其他兼容的地址也能自己填。

也可以用 ChatGPT 订阅，见[ChatGPT 订阅](chatgpt-plan.md)。

## 命令行怎么改

1. `yuki admin model show` 读出当前配置和版本号。
2. 改好文件后 `yuki admin model apply <文件> --revision <版本号>`。
3. 新密钥先放进一个环境变量，再运行 `yuki admin model secret set <名称> --from-env <环境变量> --revision <版本号>`。

## 谁能用

所有人都能查已配置的模型、思考设置、备用顺序和用量。查详细参数、向服务商查型号、切换、试连和改配置只限超级管理员。

## 限制

- 只改用途和连接参数时，保存就对新请求生效。改了向量、看图、语音或独立的搜索服务设置，要重启。
- 换模型后，缓存要重新建，第一次请求会贵一些。
- 自动接入和切换聊天主模型会先试连。手动填写密钥或指定其他用途时，保存成功不代表该服务可用。
- 同时能跑几个模型请求由 `global.llm_concurrency` 决定，默认 4，见 `/ai admin config list global`。

原理见[模型怎样选](arch-models.md)。
