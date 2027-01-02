---
name: models
kind: feature
summary: 私聊给一把 API key 接入供应商，保留主会话换其他用途，查密钥状态、调思考档位、换主模型和备用。
keywords: 模型参数, 恢复模型默认值, 模型协议, 模型能力, 新增供应商, 模型, 模型列表, 新增模型, 模型 ID, 已有连接, 编辑模型, 删除模型, 思考档位, 思考程度, 推理强度, 关闭思考, effort, 换模型, 用什么模型, api key, 密钥, 供应商, 备用模型, 切换模型, deepseek, gemini, claude, openai, gpt, 千问, 本地模型, ollama, model, fallback, global.llm_concurrency, API key 填哪里, 换成另一个模型, 自动接入, 自己配置, 丢一把 key, 补充供应商地址, 密钥和要求一起发, 不打命令, 除了主会话, 其他功能, 硅基流动
---
## 做什么

她本身不带模型，用的是部署者配置的连接。可以给不同用途选不同模型：聊天、自省、夜间整理、插件会话、[画图](drawing.md)。每个用途还能排几个备用，前面的用不了就换下一个。

看图和看视频要在主模型里声明相应能力。听语音用转写连接，搜索按选定的服务和连接执行。

## 怎么说

- “你现在用什么模型？思考开了几档？”用 `/ai admin model show` 看各用途和备用顺序，用 `/ai admin model list` 看已有配置。两条命令都列出思考开关和档位，来自环境变量的值不显示。
- “换成另一个模型。”超级管理员直接说，她来换。
- “帮我看看哪些模型还没填密钥。”超级管理员可以私聊问她。
- 看用量，见[用量](usage.md)。

## 怎么查看模型参数和恢复默认值

- `/ai admin model inspect main` 查看运行中 main 的协议、模型能力、输入输出上限、上下文窗口、超时和实际采用的协议选项。环境变量只显示 env。
- `/ai admin model options main` 列出协议支持的可调项。edit 是可编辑参数，unset 是能清除覆盖的参数。上游型号是否支持需要实际调用确认。
- `/ai admin model edit main max_input_tokens 80000` 设置输入上限。用 `/ai admin model edit main context_window_tokens 96000` 设置总窗口，用 `/ai admin model edit main max_output_tokens_limit 8192` 设置输出上限。用 `/ai admin model unset main max_input_tokens` 清除单项限制。
- `/ai admin model edit main capabilities tools,structured_output,image_input` 替换整组能力声明，用英文逗号分隔。请按型号的实际能力填写。用 `/ai admin model edit main structured_output_mode json_schema` 改为 JSON Schema。其他选项见 `/ai admin model options main`。
- `/ai admin model edit fast protocol responses` 改协议。端点和凭据保持原样，旧协议专用选项可先用 unset 清除。修改当前聊天主备型号或协议会带工具试连，可能收费，失败不保存。

## 怎么让 Yuki 用一把 API key 自动接入新模型

超级管理员本人可私聊直接发地址、密钥和型号，不需要标签或命令。例如分三行发下面的内容，把第二、三行换成自己的值。

> https://example.org/api/v3/responses
>
> 你的密钥
>
> 你的型号

接着说明“只换现在用 DeepSeek 的记忆服务，保留主会话、备用和插件”。也可以明确选择预设。缺少地址、协议或型号时，在同一任务里补充即可。她不会凭密钥前缀逐家试投。

**普通正文会进入聊天模型和消息历史。** 不想把原值交给聊天模型时，用下面的私聊密钥命令。请留意平台上的消息留存。

## 自动接入会换掉我的主模型吗

只要求新增时，原主备、画图和独立连接都保留。保存不会顺带购买聊天、识图或画图请求。测试聊天或换聊天主备时会带工具声明发请求，可能收费。

## 除了主会话，其他功能都换这个 key 行吗

可以。说清要换哪些原连接、是否包括备用。她会查已存和正在用的配置，按实际用途修改。只换主用时会保留备用。向量、语音、看图、画图、搜索和语义接话各有自己的连接和协议，不能从聊天成功推断这些能力。普通聊天能否直接看图取决于主模型。

可以请她把各用途的首选、备用、共享密钥、绘图自动选择，以及主会话、插件会话和插件直接调用的搜索和读页去向分别列出来。未设置绘图路由时，可用的自动选择见当前绘图状态。更换共享配置里的密钥会影响引用该配置的所有用途。需要保留的用途可以继续使用原配置，其他用途单独建档。

保存后可以再问“哪些已经加载，哪些还要重启，有哪些实际请求能确认”。只换路由可以复用原密钥。配置写入、运行时加载、试连、真实业务调用各自有独立依据。语义观察有单独的加载结果。想改回时，按最新目录恢复原选择和备用顺序，原来由系统选绘图连接的可以恢复自动选择。若旧密钥已被覆盖且没有其他引用，需要重新提供。

超级管理员可私聊用 `/ai admin model inventory` 查看保存和生效情况。`/ai admin model apply <JSON>` 按指定字段保存。日常直接说需求即可，Yuki 使用同一入口。可以问“哪些已经生效”。改向量、看图、语音、搜索连接或轮换密钥，都可以和聊天路由一起加载。已经开始的工作沿用原请求。保存成功不代表业务已验证。

旧版向导创建的记忆配置有时要求调用工具，却没声明工具能力。可以请 Yuki 检查自省和 Dream 缺少哪些能力。若主备都支持用普通文本返回 JSON，可按实际配置名使用 `/ai admin model edit nightly structured_output_mode text_json`。也可以换用已具备所需能力的配置。修复前对应记忆请求会在发送前报错，其他用途可以继续运行。

## 怎么新增供应商

超级管理员私聊用 `/ai admin model provider` 看供应商预设。服务器已有预设密钥时，用 `/ai admin model provider fast openai <模型ID>` 建配置，沿用预设地址和默认密钥名。首次接入可以在下面的私聊命令中同时填写密钥。使用自己的兼容接口时，用 `/ai admin model provider local custom <模型ID> chat_completions <接口地址>`，地址里不能放认证信息。这条连接初始不带密钥。需要认证时可以私聊填入。新连接按需要声明能力，新增不切换聊天。

## 怎么查密钥状态、私聊换模型的 API key

超级管理员本人在聊天平台私聊发 `/ai admin model keys`，也可以让她用 `yuki("model keys")` 查配置名和填写方法。已保存表示有保存的密钥，仅引用表示配置指向一个名字，值可能来自服务器环境。未设置表示没有引用，订阅走账户登录。查询不显示原值，也不向服务商验证。

已有可用连接时，直接让她复用连接、选型号和安排用途，无须再发密钥。要手动指定密钥的目标，请本人在私聊里发对应命令，替换尖括号里的内容。

- `/ai secret provider <新配置名> <供应商> <模型ID> <密钥>` 用供应商预设新建配置并保存密钥，不会覆盖同名配置，也不会切换聊天模型。
- `/ai secret provider <新配置名> custom <模型ID> <协议> <地址> <密钥>` 在自定义地址新建配置。协议可填 `responses`、`chat_completions`、`anthropic_messages` 或 `gemini`。地址可以是带路径前缀的基础地址。例如 `/ai secret provider night custom example responses https://example.org/api/v3 <密钥>`。也可以填对应的完整端点，Gemini 地址中的型号要与填写的型号一致，地址里请勿带认证信息、查询参数或片段。
- 旧命令 `/ai secret auto <供应商预设或完整端点> <模型ID> <密钥>` 仍可用。预设以供应商名建配置。地址以 /responses、/chat/completions、/messages 或 /models/<模型ID>:generateContent 结尾时，按对应协议建立名为 `custom` 的配置。只有基础地址或名称已占用时，用上面的 `provider` 命令明确指定协议和新名称。每条命令独立处理，不暂存密钥。保存不会自动试连。
- `/ai secret model <配置名> <密钥>` 给已有 API 配置填密钥，包括[画图](drawing.md)、夜间整理和自省用的配置。比如刚建的 fast 就填 fast。
- `/ai secret connection <embedding|vision|asr|search|search.deepseek> <密钥>` 给已有独立连接换密钥。依次是记忆向量、识图、语音识别、Tavily 和 DeepSeek 独立搜索。切换后端见[联网搜索](web-search.md)。
- `/ai secret semantic <连接名> <密钥>` 给已有的[语义接话](group-participation.md)连接换密钥。
- `/ai secret embedding <基础地址> <模型名> <维度> <密钥>` 一次新建 OpenAI 兼容的[记忆向量连接](memory-admin.md)。已有连接不会被覆盖。

只改点名的配置。其他配置即使原先共用一把密钥也不变。多个用途指向同一配置时，都会用到新密钥。是否需要重启看回执。

程序直接处理这些命令，写入记录前隐藏内容，密钥不会交给模型。聊天平台可能保留原消息，请及时撤回。不要把密钥放进群聊或管理工具参数。也可以在 Yuki Desktop 的模型设置或服务器命令行填写。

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

1. `/ai admin model use <模型配置名>`：换主模型，只能选已经配置好的。她先带上完整的工具声明发一次请求，不通就不改。服务接受声明不保证实际调用成功。原来的主模型自动排到备用第一位，接口不同接不上的，她会说明。
2. `/ai admin model fallback <模型配置名…>`：排备用顺序。
3. `/ai admin model test <模型配置名…>` 试连，不改配置，每项都可能收费。比如 `/ai admin model test main fast` 一起测两个聊天配置，按写入顺序分别报告。也可以直接说“查一下 main 和 fast，分别试连，告诉我哪些被限流”。
4. `/ai admin model rollback`：换回去。模型全都用不了时，直接发这条命令也有效。

切换后新任务用新模型。已经开始的任务默认沿用原来的主模型和备用顺序，等待或重启后也一样。原连接被删改时，不能保证沿用原模型。主模型明确未受理时，备用可以接手。看门狗会报告最近一次成功是否走了备用。

如果旧模型已经用不了，可以说「用现在的模型接着做刚才失败的任务」。能安全交接时，你可以在原任务上用 `manage_task(action=resume, id=任务ID, model_route=current)`，保留进度、预算和已完成的操作。还有请求没确认结果，或必须由原模型继续时，先核对原执行记录。

按配置名或公开型号用 `/ai admin search <词>` 查当前配置。给超级管理员的结果里有对应的查看和试连命令。`model show` 的最新成功记录列出设有备用、且已有同一主配置成功记录的用途及实际应答配置。某一轮具体经过哪些连接，要看那一轮的执行轨迹。收到限流只说明这次请求受限，不能据此确认密钥有效。服务商给出的重试间隔也不保证到时额度恢复。

## 其他用途和订阅

- `/ai admin model route memory_dream <模型配置名> [备用配置名…]` 只改夜间整理，不发测试请求。也能改自省和插件会话，用途名称见上面的查询结果。
- 用 `/ai admin model image` 查看当前画图连接和备用顺序。`/ai admin model add paint <已有API配置名> <模型ID> image_generation` 建立有独立超时的画图配置，只能用 API。用 `/ai admin model route image_generation paint` 选中它，或用 `/ai admin model route image_generation auto` 恢复自动选择。
- `/ai admin model route search <模型配置名>` 给当前聊天模型选择联网搜索连接，写 auto 恢复自动选择。
- `/ai admin model route embedding <模型名>` 修改已启用的向量连接使用的模型。看图和语音识别分别用 vision 和 asr，地址和密钥保持原样。新请求使用新模型。
- `/ai admin model plan` 查看 Yuki 本地估算的订阅用量和每周上限。官方额度看回复里的 ChatGPT 用量页。电脑上 [Codex 的订阅额度](coding-agents.md)单独查询。管理员私聊时还会看到账户名，可用 `/ai admin model limit <账户> <额度>` 修改上限，写 none 取消上限。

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

- 更换向量模型或维度时会切换索引，新索引就绪前仍可用关键词查记忆。联网已启用时可切换搜索模式。整套联网工具从关闭切到启用或反过来需要重启，同批保存的模型路由也会等待重启。
- 换模型后，缓存要重新建，第一次请求会贵一些。
- 切换聊天主模型会先试连。手动填写密钥或指定其他用途时，保存成功不代表该服务可用。
- 同时能跑几个模型请求由 `global.llm_concurrency` 决定，默认 4，见 `/ai admin config list global`。

原理见[模型怎样选](arch-models.md)。
