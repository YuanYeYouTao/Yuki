# 模型 HTTP 请求的时间归属与流式边界

2026-12-30，基线 `7b0a3d35`。依据[协议合同](../../architecture/model-providers.md)、[执行过程](../../architecture/execution-trace.md)与[输出边界](../../architecture/provider-output-boundary.md)复审。

## 问题与范围

此前五次普通直接回复，完整 HTTP 的中位时间为 7.37 秒，收到响应头和首块数据的中位时间都约 3.53 秒，订阅授权中位 0.18 毫秒。首块可能只是流式心跳。不能把这些中位数相加或相减，还不能判断 3.53 秒中实际有多少花在连通端点、写请求、等待返回。诊断中的 `transport` 累计同一逻辑调用的所有 HTTP 尝试，续期后的第二次物理尝试和首个拒绝需要各自的完整时间。

## 复审

第一轮沿派发路径。请求组装保留原 Profile、已付前缀和固定工具清单。订阅授权在每次尝试前完成，预算与来源仍在原位置核验。复用现有每次物理尝试的计时，沿 HTTP 客户端已提供的协议事件区分开始写请求、开始读响应头、收到头、收到首块数据、客户端完整读回。代理隧道的 CONNECT 和业务 POST 共享扩展，必须按真实请求方法区分。HTTP/1.1 写操作报错时客户端也可能转入读头阶段，不能把开始等待当作已发完、上游受理或可否重试的依据。

第二轮从订阅流反查。最早的事件可能是注释、响应元数据或尚未完成的调用，终帧后仍可能出现 error，取消和断流要保留原结果未知与用量语义。当前订阅适配器按原始响应整体验证状态、输出项、私有续接和计量。提早执行调用会让最终失败的响应产生外部效果。先保留完整读取，不并行预执行工具，不用内容推断完成，不延长连接寿命、改变模型或扩大重试。新计时仅用于复盘，不能凭一次观察推断服务端推理耗时。

## 先验证的反例

- 拒绝 CONNECT、直连失败或请求被中断时虚构 POST、响应头或完整返回。代理 CONNECT 不能抢占主请求的时刻。
- 订阅 401 和续期混为一次，前次结果覆盖后次，失败带用量时重复购买。普通 API 与订阅并行串样。
- HTTP 完整但 SSE 缺终帧、空体、首块后断流、主动取消混为成功。缺少阶段不填零。
- 调用方已有 trace 被替换，上传清理或令牌请求混入模型派发，或任何请求正文、密钥进入数值诊断。
- 同一请求的分段顺序错误，等响应头的时间并入读取正文，搜索与主请求混算。

复验使用本地回环服务、原执行器与隔离 SQLite，对照实际请求、取消、错误与计量。沿 `tests/integration/test_model_receive_e2e.py` 生成 `test-results/turn-latency/model/*.json`。

## 本地验收与取舍

[装配实验](../experiments/model-http-followup-2026-12-30/assembly.py)用 800 条合成消息与 18 个真实工具声明，禁止联网。预热 10 次后测 100 次，每轮核对实际请求字节与声明摘要、解析出的终帧。[一次结果](../experiments/model-http-followup-2026-12-30/sample.json)中，296,362 字节请求的装配中位耗时约 0.57 毫秒，含工具摘要约 0.10 毫秒。解析 50 个和 1,000 个增量事件分别约 0.035 和 0.63 毫秒。这些只测本地 CPU。没有依据为此维护第二份声明缓存或边收边派发调用。

追踪仍归原 `model_phases.http_seconds`。客户端开始写请求头和开始等响应头由实际 POST 的 httpcore 事件给出，遇到调用方的 trace 就保留其原回调。HTTPX 正常读完才记录本次传输结束。订阅的拒绝与重发各有一组时刻，原生搜索的独立客户端也使用相同的接收钩子。[字段和边界](../../architecture/execution-trace.md)只描述实际观测到的时间。

扩展回环验收先复现 6 项失败、4 项通过，修改后 10 项通过。拒绝代理隧道时保留空观测，HTTP 断流和取消都没有传输结束点，完整收到的无效 SSE 则有结束点且仍按原协议报错。四种协议、订阅、备用链和管理查看共 124 项回归通过，手册校验 3 项通过。本地结果不代表部署后网速或推理速度有变化。

```sh
python -B docs/history/experiments/model-http-followup-2026-12-30/assembly.py
python -B -m pytest -q tests/integration/test_model_receive_e2e.py \
  tests/integration/test_model_transport_failure_e2e.py \
  tests/integration/test_chatgpt_plan_e2e.py tests/integration/test_model_fallback_chain_e2e.py \
  tests/integration/test_yuki_ops_e2e.py::test_trace_shows_every_step_of_a_turn_in_order \
  tests/integration/test_handbook_e2e.py
```
