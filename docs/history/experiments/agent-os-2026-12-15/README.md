# Yuki 自主接续实验记录

2026-12-15 在 `3fa9ef630536215b240b1eedaece59630827e3ec` 上执行[总任务书](../../2026-12/Yuki-Agent操作系统与自主接续任务书-2026-12-15.md)。本记录保留改动前的行为。产品修复用各自的回归用例验收。

**复审结论**　让模型决定目标、委派、笔记和何时继续等待。运行时保留原要求、授权范围、已发生的调用及回执，提供下一步能直接使用的事实。现有证据支持保留 Work 的执行归属和一次性等待。没有依据强制每轮写笔记、强制做任务分类、增加模型回合或重排在线提示。

## 验收记录

| 复核项 | 结果 | 可以得出的结论 |
| --- | --- | --- |
| [P0 交错与冷重开](plan.md) · [逐例事实](results.json) | 80/80，独立复跑逐字节一致 | 私聊和直接群委托各跑五种协议。40 例交错 A、B 和闲聊，40 例覆盖同批失败、重开同一数据库、模拟发送或静默结束。原执行、回执与累计预算连续。 |
| [S1 接纳与归属](ownership/README.md) | 原有接纳、混合调用与交接恢复三组共 24 项通过。另抽跑 58 项，31 项未选 | 先执行独立读取再把请求交回原 Work，可能多一个保存读取回执的根。两种路径都只交一条补充。按根数统计任务会多算。 |
| [S2 终态接续与 S3 跨会话](continuation/plan.md) · [逐案结果](continuation/results/) | 3/3 | 已完成的 A 仍保留原来源、计量与效果。新事件可以开 B 承接。私聊材料未进入群请求。目录元数据仍可按原合同查询。 |
| [S3 新查询读取笔记](note-access/README.md) · [对照](note-access/results.json) | 9 个场景完成，复现一处差异 | 遗忘无关人物推进全库隐私代次。自动装配隐藏笔记，新查询仍读出旧笔记。遗忘影响当前群时原 Work 被清退。未证实跨人泄漏。 |
| [F13 等待与权限中断](interrupt/findings.md) | 第一轮 8 项，第二轮 9 项，独立复跑共 17 项通过 | B 仅有进展时不会叫醒只等 A 的父项。B 请求授权时父项需要立即决定，旧的一次性等待结束。回答后可按原时刻重新登记。 |
| [S4 可见范围](visibility.md) | 逐段读码，与 P0 对照 | 说明当前公共历史、未观察轮、笔记和回执窗口。已付原链、暂停、子项单列。 |
| [S5 补丁组合与 S6 盲测判分](patches/README.md) | 6 个检查点各实跑 16 种组合。7 格逐步发卡。普通模式与 Python 优化模式均与两份结果一致 | 叠加两份补丁可能重复迁移。兼容修订后两者又可能缺一不可。评分可识别过期判断、错误引用、额外与未报请求。未测真实模型水平。 |

P0 的协议覆盖 Responses、Chat Completions、Anthropic、Gemini 和 DeepSeek。末段未观察的工具轮可能保留被拒的调用参数，必须连同原执行键及失败回执理解，正式笔记仍取最后一次成功更新。反过来，更新成功后同批等待失败，成功的更新不会回滚。这里只模拟网关和模型端点，没有真实发信或付费模型试验。

F13 第二轮纠正了第一轮只看等待表得出的推断。强行留下旧计时，在已接纳完成的场景里会多出一条信号，模型没有再次执行。若用户要求在指定时刻复查，模型可以重新登记绝对时间。基线的实验脚本从数据库换算了这个时刻，尚未证明可从工具结果直接复制。相同的相对时长会从重新登记时开始算。

## 与原委派的边界

- [#843](https://github.com/YuanYeYouTao/Yuki/issues/843) 核对本轮结果、此后活动和原生后台任务。无回执时保留未知。
- [#844](https://github.com/YuanYeYouTao/Yuki/issues/844) 核对已读修订之后的有效交付。提问、授权和断线可中断，一般进展与排队确认不能替代结果。
- S7 依赖 [#845](https://github.com/YuanYeYouTao/Yuki/issues/845) 的真实协议边界抓取。比较现行装配、动态材料后移、工作期间公共边界固定和逐根保留边界。分别核对压缩、撤回、窗口外未决、回执修订和插话顺序。上述离线实验不计入 S7，也不能证明供应商缓存命中或节省金额。

## 复现

准备仓库的 Python 3.12 虚拟环境和对应平台的原生扩展。在仓库根使用以下命令，把实验复制到独立基线再运行，避免覆盖当前工作区。执行结束保留临时目录供核对。开发机有时会报告 SQLAlchemy 对会话和旧别名两表循环外键的排序警告。

```sh
(
  set -eu
  root="$PWD"
  # 基线摘要包含 probe 相对路径，临时检出沿用原目录。
  lab=docs/architecture/experiments/agent-os-2026-12-15
  tmp="$(mktemp -d)"
  echo "$tmp"
  git archive 3fa9ef630536215b240b1eedaece59630827e3ec | tar -xf - -C "$tmp"
  mkdir -p "$tmp/src/yuki/_native" "$tmp/$lab"
  cp -R "$root/src/yuki/_native/." "$tmp/src/yuki/_native/"
  cp -R "$root/docs/history/experiments/agent-os-2026-12-15/." "$tmp/$lab/"
  cd "$tmp"
  export PATH="$root/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
  python -B "$lab/replay.py" --check
  cp "$lab/continuation/continuity.py" tests/integration/test_research_continuity.py
  cp "$lab/note-access/probe_note_access.py" tests/integration/test_research_note_access.py
  cp "$lab/interrupt/probe_interrupt.py" tests/integration/test_research_interrupt.py
  cp "$lab/interrupt/probe_action.py" tests/integration/test_research_action.py
  python -B -m pytest -q -p no:cacheprovider --basetemp=test-results/os-more-tmp \
    tests/integration/test_research_continuity.py tests/integration/test_research_note_access.py \
    tests/integration/test_research_interrupt.py tests/integration/test_research_action.py
  diff -r "$lab/continuation/results" test-results/os-continuation/facts
  python -B -m pytest -q tests/integration/test_group_work_attribution_e2e.py \
    tests/integration/test_work_mixed_admission_e2e.py tests/integration/test_work_handoff_resume_e2e.py
  python -B "$lab/patches/run.py"
  python -B "$lab/patches/s6_check.py"
)
```

额外 58 项的筛选条件和命令见[归属核对](ownership/README.md#复现)。F13 的相对等待偏移量随实际处理耗时变化，比较时核对是否重新起算、投递次数、状态及唤醒事实。脚本化测试只能回答在模型已作出给定选择时，运行时实际做了什么。
