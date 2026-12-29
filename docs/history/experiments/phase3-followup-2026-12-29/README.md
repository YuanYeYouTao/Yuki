# 第三阶段上线后复查

2026-12-29，基线 Yuki 1d73ee82、Desktop 615cb322。见[任务书及设计复审](../../2026-12/phase3-followup.md)。下列数据分开记录本地回放与实装观察，耗时仅作同机参考。

## 可重复验证

在已配置项目依赖和原生 SQLite 扩展的仓库根目录运行。保留本轮 XML、合成计时与测试生成的 JSON。桌面端另用 Playwright 运行 chat-refresh、work 和 message-receipts 的对应场景。

```sh
p=test-results/phase3-followup
mkdir -p "$p"
d=docs/history/experiments/phase3-followup-2026-12-29
python "$d/replay.py" >"$p/synthetic.json"
YUKI_RUNTIME_SAMPLE="$PWD/$p/runtime" python -m pytest -q \
  tests/integration/test_personal_notifications_e2e.py \
  tests/integration/test_runtime_checkpoint_reuse_e2e.py \
  'tests/integration/test_runtime_dispatch_cost_e2e.py::test_long_prefix_and_cold_read[8-8192]' \
  tests/integration/test_diagnostic_burst_e2e.py \
  tests/integration/test_diagnostic_commit_shutdown_e2e.py \
  tests/integration/test_runtime_memory_overlap_e2e.py \
  tests/integration/test_dream_relation_revalidation_e2e.py \
  tests/integration/test_joint_delivery_e2e.py --junitxml="$p/recheck.xml"
```

## A–C 个人通知

五设备回放包括共享电脑机主、受权人、各自合并目标和无关人。由真实订阅和带鉴权的 Client API 模拟前台读取 me、character/status 和当前会话 events。另用渲染端核对已打开面板的读取。

| 单次提交 | 唤醒设备 | 订阅快照 SQL | 前台聊天 GET | 聊天读取 SQL |
| --- | ---: | ---: | ---: | ---: |
| 仅插件私有 KV | 5 → 0 | 35 → 0 | 15 → 0 | 145 → 0 |
| 仅共享委托进度 | 5 → 4 | 35 → 28 | 15 → 0 | 145 → 0 |

旧端对进度仍做 12 次通用 GET。工作、步骤、委托和操作回执的必要读取另计。审批、终态、撤销、重复投递、合并后身份、混合变更和配对码均独立验证。维护代数随真实提交推进。

## D 多轮衔接

本地模型替身，8 轮各 8192 字节，同路径六组交错。10 次请求、9 次工具、28 次检查点和 662 次文件核验保持，冷读恢复 22 条消息。分类 728 → 364 次，协议对象 UPDATE 28 → 8，SQL 总计 1191 → 1171。中位耗时 455.51 → 421.95 ms，轮间间隔合计中位数 349.94 → 317.80 ms，六组中五组下降。另一次不同路径且有并发负载的结果为 590.96 → 673.68 ms。尚不能推断高负载下稳定提速。

## E–F 后台与诊断

四组 AB/BA，每组每入口各 20 个前台请求，同时进行后台记忆工作。下表为本地分解采样。已有父轨迹的计时不包含此前读取隐私代次。

| 入口 | 前台等待 p95，ms | 每轮落库计量 |
| --- | ---: | ---: |
| 同步兼容 | 13.681 → 8.785 | 26 → 26 |
| 生产顶层 | 4.593 → 4.078 | 24 → 26 |
| 已有父轨迹 | 0.626 → 0.379 | 24 → 26 |

两种异步装配各轮缺样从 5 条到 0 条，最后排空中位时间增加约 3–4 ms。另一次阻塞消费者回放中，21 次物理请求留存计量 15 → 21，轨迹 48 → 63，健康状态报告的预留字节 33,530,306 → 4,169,869。该指标不等同进程实际内存。关停交错覆盖已确认写入、隐私撤回零行和提交应答丢失。只有实际插入且已确认提交时发出通知。Dream 复查仍拒绝相关边的替换和增删。

## G 首次确认与轮次结束

`replay.py` 从临时 SQLite 运行报告并核对重叠、重复确认、缺样、未配对与截断。实装可在本机对有权访问的数据库运行 `python "$d/trace.py" "$DATABASE" --since "$START_UTC"`。按内部会话、轮次和源事件分组，模型与工具按操作关联。默认最新 8000 条，检查 truncated 与缺失起点的分组数。输出仅包含相对时间、分组序号和计数。未确认、跨会话和非出站事件不计入交付。按同一轮真实出站事件去重。最后一次确认只代表本轮观察到的最后一条，不能判定整项工作已经完成。

升级前同一工作五次接续，均无新聊天入口。时间从 turn_start 起算，模型列是首次确认前的区间并集，工具列只含模型区间外部分。HTTP 嵌套时间不重复相加。

| 首确认 s | 模型 s | 工具 s | 其余 s | 首确认前请求数 | 本轮最后确认 s | 轮次结束 s |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 17.354 | 16.381 | 0.777 | 0.196 | 2 | 17.354 | 23.161 |
| 25.533 | 23.435 | 0.638 | 1.460 | 4 | 27.150 | 31.249 |
| 35.694 | 31.688 | 0.951 | 3.056 | 3 | 38.229 | 43.938 |
| 7.797 | 6.550 | 0.929 | 0.318 | 1 | 9.287 | 15.864 |
| 8.222 | 7.252 | 0.798 | 0.172 | 1 | 10.374 | 15.270 |

首请求缓存 40,063 个 token，输入 55,983–57,753 个，首次确认前没有物理重试。同名任务查询的参数有差异。未改变模型路由、可用上下文、工具次数或发言决策。缺少独立新聊天、冷启动及升级后同类样本，无法从以上工作接续外推。
