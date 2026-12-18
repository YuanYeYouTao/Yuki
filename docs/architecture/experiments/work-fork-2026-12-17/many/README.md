# 三根真实轨迹：第一版与 B1 的累计成本

`actual.json` 只含匿名统计：一个会话、一个滚动小时内三个根的 23 次 `business_resume` 首请求，记录相对时间、输入与命中、回执与笔记的条数和字节数、公共压缩时刻。不含聊天正文、ID 或密钥。先列的失败情形见 [failure-cases.md](failure-cases.md)。

## 复现

```sh
python -m pytest -q tests/integration/test_work_three_root_trace_e2e.py
python docs/architecture/experiments/work-fork-2026-12-17/many/tree.py \
  test-results/work-three-root-trace/trace-3root.json
```

E2E 走真实 SQLite、调度器、journal、上下文装配和 DeepSeek Responses 序列化，只在 HTTP 边界脚本化模型回复，不发付费请求。轨迹在计划的四个时刻把软触发设为运行时刚准备好的那份请求的本地估值，这份请求正好越线，去掉已覆盖的公共历史后又低于触发值，所以 P 是否先做预检（#903）都会在同样的时刻买 P。产物只存位置、大小、哈希和核对结果。`tree.py` 用同目录的 `simcore.py` 重放：DeepSeek Flash 按 token 级最长公共前缀、128 取整、无 TTL，成本 = 未命中 + 0.02 × 命中。

## 结果（23 次计分唤醒，chunk 粒度）

| 装配 | 回执时间字段 | 成本 | 相对现行 |
|---|---|---:|---:|
| 现行单条材料 | 无 | 199,952 | — |
| 第一版分批 + select | 无 | 162,603 | −18.68% |
| 第一版分批 + select | created、updated | 181,739 | −9.11% |
| B1 + select | created、updated | 168,070 | −15.94% |

同样带时间字段时，B1 比第一版少 7.52%。TTL 为 600 秒时少 5.35%，300 秒时少 1.36%。只按整条消息匹配（item 粒度，下界）时，B1 为 195,922，第一版为 185,641，B1 多 5.5%。所以 B1 的收益依赖 DeepSeek 这类按 token 读前缀的供应商。

时间字段使每次唤醒约多 950 个输入 token。没有它，模型分不清迟到结算的旧执行和早结算的新执行（见任务书“B1 实施”一节的语义质检）。因此比较布局时，应在同样带时间字段的前提下比。
