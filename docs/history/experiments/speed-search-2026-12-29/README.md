# 检索、读页与投递回放

2026-12-29，基线 `c6832396` 加本轮并行、独立读页和缓存修改。[分项调研](../../2026-12/speed-search-study.md)列出失败矩阵。[回放脚本](replay.py)没有在线采样入口。

## 六题外部样本复核

用[原脚本](../phase3-replay-2026-12-29/web.py)重算本机留存的 36 次原始请求，与[逐题摘要](../phase3-replay-2026-12-29/public-summary.json)完全一致。另逐题核对提问、预选网址以及成功响应中搜索来源 URL 列表和读页正文长度、锚点。原文不入库。下表来自同日先前的外部样本，本轮没有新购外部请求。

| 方法 | 检索中位 | 前五项目标网址匹配 | 读页中位 | 正文锚点出现 |
|---|---:|---:|---:|---:|
| DeepSeek Search、Fetch | 0.807 s | 0/6 | 8.003 s | 4/6 |
| Tavily Search、Extract | 2.226 s | 3/6 | 0.753 s | 5/6 |
| Flash Bridge、本地直读 | 6.293 s | 0/6 | 1.530 s | 5/6 |

检索匹配按主机和去尾斜线后的路径严格相同计算，可能漏掉等价页面。Bridge 来源顺序不能视作引擎排名。读页按预选网址另测，含失败。不能把两列耗时相加当成实际首响，或把锚点当作答案质量。选择独立检索可以缩短外部等待，也可能需要更多轮核证。部署选择由管理员决定。

## 合成上游与真实调度

复用六题输入，每组各题一次。测试在本机走 OneBot 事件归一化、Main、模型 HTTP 协议、真实工具执行及 HTTP 请求序列化。搜索和提取使用 DeepSeek Search 与 Tavily Extract 的现行适配器，拦截外呼并生成合成来源与正文，每次等 60 ms。模型替身用实际工具回执里的 URL 发起依赖读取，用原摘录或正文构造答案。发送沿 Social，模拟平台确认后读取模型收到的发送事件与操作号。24 轮每轮只确认一条，内容与对应回执相符。

| 场景 | 调度并行度 | 每轮模型请求数 | 上游区间总和中位 | 上游区间并集中位 | 入站到首次平台确认中位 |
|---|---:|---:|---:|---:|---:|
| 单条搜索 | 2 | 3 | 61.03 ms | 61.03 ms | 151.65 ms |
| 搜索后依据结果读页 | 2 | 4 | 124.12 ms | 124.12 ms | 253.79 ms |
| 两条独立搜索 | 1 | 3 | 122.74 ms | 122.74 ms | 230.18 ms |
| 两条独立搜索 | 2 | 3 | 121.71 ms | 61.24 ms | 155.15 ms |

每轮请求数包含发送回执后的收尾。两条独立搜索在并行度 2 时六题全部重叠，原证据按工具调用号配对。依赖读页全部发生在模型收到上一条结果并再次派发之后。以上两种并行度使用同一版代码，差异能解释固定等待下的调度效果，不能衡量真实模型生成、平台网络、搜索质量或线上提速。

[另一个端到端用例](../../../../tests/integration/test_read_backend_e2e.py)让先到的 HTTP 调用等待后一条进入。一搜一读反序完成后按原顺序进入模型，发送得到原操作和事件号。重复的同一规范化 Bridge 查询保留两份工具回执、一条真实辅助模型用量记录。在缓存写入过程中连续两次取消持有者时，原先可触发两次外呼。等待该写入结束再释放键锁后，保持一次外呼。无搜索时仍可指定读页服务，插件 SDK 与主聊不串接收方。测试只使用合成凭据。

## 复跑

在仓库根目录用已安装项目依赖的 Python 执行。默认只核对公开摘要并回放本地服务。若另有原始六题文件，可将路径传入 `YUKI_PUBLIC_SEARCH_DATA` 以追加逐条校验。重跑保留自己的输出目录，时间仅供观察。

```sh
mkdir -p test-results/speed
python -m pytest -p tests.conftest -q -o tmp_path_retention_policy=failed \
  docs/history/experiments/speed-search-2026-12-29/replay.py \
  --junitxml=test-results/speed/search-bench.xml
python -m pytest -q -o tmp_path_retention_policy=failed tests/integration/test_read_backend_e2e.py \
  --junitxml=test-results/speed/search-routes.xml
```

`test-results/speed/search-historical.json` 的 `verified_original` 标明是否拿到原件。四份 `search-replay-*.json` 保留每个场景观测到的请求区间、模型派发时间、原回执号和首次确认时间。`search-metering.json` 与 `search-timeline.json` 保留重复查询及一搜一读的实测证据。
