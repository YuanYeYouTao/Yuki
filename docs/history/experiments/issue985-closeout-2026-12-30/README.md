# 同题检索、读页与交付核对

[总验收 #985](https://github.com/YuanYeYouTao/Yuki/issues/985) · 基线 `7bc3e6a8` · 2026 年 12 月 30 日

## 先列反例

- 不同服务结果缺题、重题、行序不同，按位置错配。按同一份公开题目编号对齐原检索和独立读页，核对题目集合、原耗时分布和错误，保留未命中、获取失败与正文缺锚点的区别。
- 将预选 URL 当成搜索实际返回，将读页锚点当成有效答案，把同日的两批调用拼成一次搜后读。仅列同题两项独立观察，不跨请求相加。未保留原文时不声称重查过网页。
- 将模拟摘录、工具回执、平台首次确认、末次确认和客户端显示混为一谈。按原工具调用、脚本答案、平台收到的内容和成功回执验证单段交付。分段回放按原实验的首段、带答案段和末段分列。
- 独立请求串行、依赖读取抢跑、并发回执错配、重复计时。沿用原测试的依赖和并行断言，对并行上游取区间并集，另列独立模型、Main、外部服务和网页调用。
- 缺少计量时把账单写成零，或用模拟请求折算真实成本。计时、请求和价格分别核对，只对有同一执行依据的记录归集。复验仅读公开摘要与本地替身，不加载用户请求、供应商凭据或付费调用。

## 真实后端同题对照

沿用 [12 月 29 日六道公开题、目标网址和原文锚点](../phase3-replay-2026-12-29/web.py)。核对 [36 条脱敏摘要](../phase3-replay-2026-12-29/public-summary.json)，按题号重排，复算六组 P50 和 P95。三种搜索各有六次返回。检索列为前五个可见来源中命中预选主机及路径的位置，没有精确命中时记为「无」。Bridge 可见次序不代表引擎排名。读页使用预选 URL，各格记录原采样是否找到锚点，分布包含错误返回。

| 题号和锚点 | DeepSeek Search | Tavily Search | Flash Bridge | DeepSeek Fetch | Tavily Extract | 直读 |
|---|---|---|---|---|---|---|
| release · 3.14.0 | 无 | 1 | 无 | 未见 | 有 | 有 |
| docs · TaskGroup | 无 | 无 | 无 | 有 | 有 | 有 |
| paper · Vaswani | 无 | 无 | 无 | 有 | 未见 | 有 |
| community · git reset | 无 | 1 | 无 | 拒绝 | 有 | HTTP 错误 |
| zh · TaskGroup | 无 | 无 | 无 | 有 | 有 | 有 |
| recent · 2026 | 无 | 1 | 无 | 有 | 有 | 有 |
| P50 秒 | 0.807 | 2.2255 | 6.293 | 8.0025 | 0.753 | 1.53 |
| P95 秒 | 1.529 | 3.438 | 9.58 | 21.707 | 2.547 | 2.875 |

社区题有精确命中，同时两条读页路径失败。英文、中文文档题没有精确命中，已知地址的三条读页路径都能找到锚点。全文可能来自等效链接，单个锚点也无法证明版本答案正确。独立检索在本批次以 DeepSeek 耗时最低，按已知地址读页以 Tavily 耗时最低。保留分开选择和原默认路由。未取得同批原订阅 Bridge、真实答案与引用、平台回执或逐笔账单。**真实每个有效答案成本和整轮提速未知**。

按[实验当日记载的单价和口径](../../2026-12/phase3-search.md)做独立服务估算。DeepSeek Search 六次返回非空来源，按每千次成功请求 5 元估算共 0.030 元。Fetch 五次有正文，按同单价估算共 0.025 元，其中一次未出现锚点。两批请求相互独立，估算未含主模型、额外读取或重试。Tavily、Flash Bridge 缺少本次计价单位或用量，未估算。

## 2026 年 12 月 30 日同题本地回放

[原回放](../speed-search-2026-12-29/replay.py)沿用六个问题与实际调度，模型运行在回环地址，检索和读取使用合成 HTTP 响应，每次模拟等待 60 毫秒。并集只含替身内的等待。计时从调用 `scene.say` 前到模拟平台返回确认。每轮只发送一段，核对模型拿到的工具结果、平台收到的文字和 Social 成功回执。[24 轮逐条数据](replay.csv)保留脚本答案。双搜按原顺序用下一题配对，含最后一题回到第一题。Main 次数含确认后的收尾。每组 6 轮，最近秩 P95 等于最大值。

| 路径 | 每轮 Main / REST | 模拟上游等待并集 P50 毫秒 | 单段确认 P50 / P95 毫秒 |
|---|---|---:|---:|
| 单搜 | 3 / 1 | 62.06 | 142.23 / 227.41 |
| 依搜索结果读页 | 4 / 2 | 123.50 | 217.29 / 280.32 |
| 独立双搜串行 | 3 / 2 | 124.09 | 207.14 / 259.44 |
| 独立双搜并行 | 3 / 2 | 62.32 | 139.35 / 186.23 |

五项检查全部通过。独立双搜并行的六轮均有重叠，依赖读取均发生在主模型拿到搜索结果后。单段确认只验证脚本结果的交付。另见[分段对照的 48 条记录](../search-critical-path-2026-12-30/README.md)和[真实流量的首次与末次确认](../turn-critical-path-2026-12-30/traffic.md)。三批输入、计时起点和答案证据各异，不能互相替代或合并计费。

## 复跑

使用仓库开发环境，从仓库根目录执行。每次新建独立工作目录，输出 JUnit、四组回放及无标识 CSV。原摘要只复核字段和时间分布，未重取历史响应。

```sh
set -eu
root=$PWD
p="$root/docs/history/experiments"
mkdir -p test-results/issue985-closeout
run=$(mktemp -d "$root/test-results/issue985-closeout/run.XXXXXX")
cd "$run"
env -i HOME="$run" PATH="$PATH" TMPDIR="$run" LANG=en_US.UTF-8 \
  NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost \
  PYTHONPATH="$root:$root/src:$root/packages/yuki-agent-connector/src" \
  "$root/.venv/bin/python" -B -m pytest -q -p no:cacheprovider -p tests.conftest \
  -o tmp_path_retention_policy=failed --basetemp "$run/pytest" --junitxml "$run/junit.xml" \
  "$p/speed-search-2026-12-29/replay.py"
"$root/.venv/bin/python" -B "$p/issue985-closeout-2026-12-30/summarize.py" "$run"
```
