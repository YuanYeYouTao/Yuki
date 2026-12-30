# 从原入站到桌面端看到答复

[任务及反例](../../2026-12/turn-critical-path.md) · [真实流量的服务端分布](traffic.md) · [分段搜索实验](../search-critical-path-2026-12-30/) · [检查点实验](../checkpoint-cost-2026-12-30/)

## 复验

Desktop 使用 [8fde5279](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/tree/8fde5279736977faf704132cb595e3e3870395b3)，安装锁定依赖和对应 Electron。服务端使用当前虚拟环境和原生 Vec1。macOS 本机从服务端项目根目录执行，两个项目互为同级目录。

```sh
(cd ../Yuki-Desktop && node_modules/.bin/electron-vite build)
d=docs/history/experiments/turn-critical-path-2026-12-30
out=test-results/critical-path
export NO_PROXY=127.0.0.1,localhost
bash "$d/desktop.sh" ../Yuki-Desktop "$out/new1"
bash "$d/desktop.sh" ../Yuki-Desktop "$out/old1" 34c62452
bash "$d/desktop.sh" ../Yuki-Desktop "$out/old2" 34c62452
bash "$d/desktop.sh" ../Yuki-Desktop "$out/new2"
.venv/bin/python -B -m pytest -q tests/integration/test_local_delivery_trace_e2e.py
```

[脚本](desktop.sh)在 Desktop 测试目录创建临时用例，结束后清理。带版本参数时仅供复现本次缺少本地投递轨迹的旧基线，导出该提交源码，复用同一 Vec1。每次起独立 SQLite、参考服务端、Electron 配置目录和实际 IPC。服务端启动时先发布一条参考附件，预热不计入对话。使用[脚本模型和回环检索替身](desktop.py)，检索只给索引和链接，读页才给出正文数字。发送前检查原证据进入请求。每次在输入框依次提交三组直接回答、单次搜索、搜索后读一页。检索题第一段即答案，第二段为原出处。

[显示观测](display.spec.ts)用前台动画帧读取视口内可见的消息元素。每题文本含独立编号，最后按原入站内部事件查该轮的实际结果 ID 和终态。显示取首次能读到该条可见 DOM 的帧，不能代表物理屏幕扫描或人眼已读。关闭参考服务后[核对](verify.py)同一会话的出站事件、成功 Social 回执、同轮投递诊断和实际外部调用数。每次留有 visible.png、display.json 和 Playwright 报告。无真实用户、入口凭据或付费请求。

## 实测

[36 条样本](display.csv)按入站 observed_at 起算，单位毫秒，表内为每版每种路径六次中位数。首、末回执取已成功的原操作 updated_at，写入时刻略早于事务返回。first_link 是确认提交后记录诊断的时刻，end 是主循环结束时刻。完整显示取最后出现的那一段。分开报告从界面点击至入站的本地时间，不纳入服务端等待。

| 任务 | 首回执 | 末回执 | 答案可见 | 全部可见 | 主循环结束 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 直接回答 | 128.5 → 117.5 | 128.5 → 117.5 | 178 → 177.5 | 178 → 177.5 | 147.5 → 135 |
| 搜索 | 476 → 462 | 542.5 → 532 | 535 → 517 | 632.5 → 633 | 728.5 → 756 |
| 搜后读页 | 653 → 639.5 | 702.5 → 713.5 | 700 → 709.5 | 778 → 818.5 | 956 → 968.5 |

两版各有 30 条已确认的回复分段。旧版没有一条 App 出站的投递诊断，新版 30 条都关联原轮次，无重复。独立 HTTP 回放中，空发送原先就无投递，单段和双段原先各缺一、两条关联。现三个场景全部通过，重放原提交没有新增关联，未虚构远端传输耗时。

整轮耗时受本机负载、执行顺序和前台刷新影响。搜后读页的完整显示中位数增加 40.5 毫秒。首次探索的一组九题对照也出现回退，三种路径的完整显示中位数分别为 192 → 222、706 → 772 和 837 → 967 毫秒。采样期间还有本地检查并发运行，没有隔离出单个因素。不能据此认定客户端提速，或推断真实搜索质量、外部服务和用户网络的耗时。
