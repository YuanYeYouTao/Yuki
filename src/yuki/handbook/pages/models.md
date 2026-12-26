---
name: models
kind: feature
summary: 模型：换主模型、加备用模型、换密钥，支持哪些服务商，不同用途怎么分开。
keywords: 模型, 换模型, 用什么模型, api key, 密钥, 供应商, 备用模型, 切换模型, deepseek, gemini, claude, openai, gpt, 千问, 本地模型, ollama, model, fallback, global.llm_concurrency, API key 填哪里, 换成另一个模型
---
## 做什么

她本身不带模型，用的是部署者配置的连接。可以给不同用途选不同模型：聊天、自省、夜间整理、插件会话、[画图](drawing.md)。每个用途还能排几个备用，前面的用不了就换下一个。

看图、看视频、听语音、联网搜索，先看主模型和同一把密钥能不能做。

## 怎么说

- “你现在用什么模型？备用是哪些？”谁都能用 `/ai admin model show` 看各用途和备用顺序，用 `/ai admin model list` 看可选配置。
- “换成另一个模型。”超级管理员直接说，她来换。
- 加新的服务商和密钥：在 Yuki Desktop 的模型设置里填，聊天里不能填密钥。
- 看用量，见[用量](usage.md)。

## 在聊天里换

1. `/ai admin model use <模型配置名>`：换主模型，只能选已经配置好的。她先带着工具真的请求一次，不通就不改。原来的主模型自动排到备用第一位，接口不同接不上的，她会说明。
2. `/ai admin model fallback <模型配置名…>`：排备用顺序。
3. `/ai admin model test <模型配置名>`：只试一下，不改，有一点费用。
4. `/ai admin model rollback`：换回去。模型全都用不了时，直接发这条命令也有效。

切换后新任务用新模型。已经开始的任务会沿用原来的主模型和备用顺序，等待或重启后也一样。原连接被删改时，不能保证沿用原模型。主模型明确未受理时，备用可以接手。看门狗会报告最近一次成功是否走了备用。

## 其他用途和订阅

- `/ai admin model route memory_dream <模型配置名> [备用配置名…]` 只改夜间整理，不发测试请求。也能改自省、插件会话和画图，用途名称见上面的查询结果。`/ai admin model route image_generation auto` 恢复自动选择画图连接。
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

所有人都能查当前模型、备用顺序和用量。切换、试连和改配置只限超级管理员。

## 限制

- 只改用途和连接参数时，保存就对新请求生效。改了向量、看图、语音或独立的搜索服务设置，要重启。
- 换模型后，缓存要重新建，第一次请求会贵一些。
- 切换聊天主模型会先试连。其他用途保存配置不会验证密钥真的能用。
- 同时能跑几个模型请求由 `global.llm_concurrency` 决定，默认 4，见 `/ai admin config list global`。

原理见[模型怎样选](arch-models.md)。
