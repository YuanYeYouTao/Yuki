# 消息到确认的等待对照

[任务和复审](../../2026-12/turn-latency.md) · [本机隔离样本](samples.json)

## 复验

在项目根目录、Python 3.12 开发环境下运行。终端用例需要 POSIX，视频套件需要 ffmpeg 和 ffprobe。测试网络仅使用回环，数据库和模型服务均为隔离样本。

```sh
export NO_PROXY=127.0.0.1,localhost,::1
export no_proxy="$NO_PROXY"
out=test-results/turn-latency
mkdir -p "$out"
python -B -m pytest -q \
  tests/integration/test_command_dispatch_e2e.py \
  tests/integration/test_command_history_e2e.py \
  tests/integration/test_social_projection_e2e.py \
  tests/integration/test_work_source_encoding_e2e.py \
  tests/integration/test_model_receive_e2e.py \
  tests/integration/test_native_video_e2e.py \
  tests/integration/test_yuki_ops_e2e.py \
  tests/integration/test_handbook_e2e.py \
  --junitxml="$out/acceptance.xml"
git show 3a55b812:src/yuki/runtime/work_source_guard.py > "$out/original_guard.py"
PYTHONPATH="$out:.:src:packages/yuki-agent-connector/src" \
  python -B docs/history/experiments/turn-latency-2026-12-30/compare.py
```

产物在 `test-results/command-{dispatch,recovery,history}.json` 和 `test-results/turn-latency/` 的 `social/`、`model/`、`context-*.json`、`comparison.json`。基线在实施前用当时的回放场景采集，后续断言还覆盖了新发现的还原和视频计时错误。命令时长只作单次观察。E2E 以执行次数、顺序和回执判断行为，不按本机耗时验收。

| 观察项 | 旧路径 | 改后 |
| --- | ---: | ---: |
| 空闲后第一条短命令，从入账请求到返回 | 1,009.59 ms | 29.18 ms |
| 同时提交四条短命令，最晚一次取回 | 2,525.14 ms | 139.95 ms |
| 8,192 条已完成历史，活动查询 SQLite 指令 | 32,875 | 167 |
| 同一历史下旧 ACP 查询指令 | 32,827 | 71 |
| 四段发送 SELECT / 出站事件装载次数 | 102 / 8 | 90 / 4 |
| 四段发送，来源正文与分段字段经 ORM 累计装载 | 4,718,952 B | 0 B |
| 512 条上下文首次核验中位 / p90 | 22.51 / 35.43 ms | 8.98 / 9.72 ms |

- 命令用真实 Manager、SQLite、Supervisor，以本机进程退出替代容器 PTY 关闭。断连无终态时仍靠巡检。还原失败用 FakeDocker 复现，覆盖重新创建、原始 FIFO、取消、真实退出和持久完成通知。
- 另在与部署镜像相同的 SQLite 3.46.1 隔离容器中固定 6 个普通活动项、6 个旧 ACP 项和 2 个待迁移项。历史从 1 千增至 10 万，普通活动查询的九次中位从 0.034 增至 5.34 ms，加索引后分别约 0.011 和 0.011 ms。10 万条首次建索引约 8.50 ms。会话多、活动任务多时仍要处理这些实际任务。
- 发送用录制式 OneBot。来源字段装载量单独以 512 KiB 消息测量，零表示未通过 ORM 实体装载这两列。授权、来源检查和平台实际传输都还存在。
- 上下文交替运行同一批 SQLite 数据的两个编码器，预热两对后测 24 对。p90 取最近秩。旧 codec 2 和 3 逐字节核验另见 E2E。首次核验仍与选中内容大小相关。
- 新计时区分订阅授权、响应头、首块和整次 HTTP、单条平台发送。不能单凭这些数值拆出供应商排队、实际推理、QQ 内部处理或终端显示延迟。

## 实际终端传输和服务巡检

[隔离结果](execd-samples.json)中，使用同一个 execd 可执行文件、同一版本的 Supervisor 和 Linux arm64 镜像，在与真实环境断开的容器内运行。每次十条命令，普通终端和 TTY 交替，最后一条以 7 退出。验证真实 WebSocket、输出、退出码和持久完成通知。每条命令结束才提交下一条，间隔从 0 增至 270 毫秒，旧版的排队等待受巡检相位影响。一次试验的返回中位数从 894.23 降至 84.54 ms。进程退出到 Manager 返回从 449.18 降至 5.39 ms，新版十条均观察到原连接关闭。没有挂载线上卷、使用线上凭据、向运行中的 Manager 提交命令或触发模型请求。

复验时在项目根目录给 `IMAGE` 指定已在本机的 Bot 镜像，`EXECD_CONTAINER` 指向含有相同版本 execd 的环境镜像所建容器。基线用 3a55b812 镜像，改后用本次构建。若复用旧镜像测候选，启动后、运行探针前，把候选的 `persistent.py`、`environment_snapshots.py`、`legacy_acp.py` 复制到临时容器的 `/app/.venv/lib/python3.12/site-packages/yuki/sandbox/`。两种实验均仅复制 execd 程序，不复制环境数据。

```sh
(
  set -eu
  cid=$(docker create --network none --pull=never --cap-drop=ALL \
    --security-opt no-new-privileges --entrypoint sleep "$IMAGE" 110)
  trap 'docker rm -f "$cid" >/dev/null' EXIT
  docker cp "$EXECD_CONTAINER:/opt/opensandbox/execd" - | docker cp - "$cid:/tmp/"
  docker start "$cid" >/dev/null
  docker exec "$cid" mkdir -p /opt/yuki-runtime
  docker cp src/yuki/sandbox/environment_supervisor.py "$cid:/opt/yuki-runtime/supervisor.py"
  docker exec "$cid" ln -s /tmp/probe/manager/environment-jobs /var/lib/yuki-runtime
  docker exec -u 1000:1000 -w /tmp -e HOME=/tmp -i "$cid" python -B - \
    < docs/history/experiments/turn-latency-2026-12-30/execd_probe.py
)
python -B -m pytest -q tests/integration/test_command_observation_e2e.py \
  tests/integration/test_restore_recovery_e2e.py
```

`test-results/command-observations.json` 和 `service-observations.json` 记录读放大。84c4111b 的等待超时读了 4 页，改后只读游标所需的 1 页。服务恢复只看当时的执行状态，真实请求日志和状态仍可取输出。128 个活跃服务各有 32 KiB 输出时，单次巡检的本地中位时间从 24.16 降至 0.50 ms。还原重试在模拟 Docker 中验证，见 `test-results/turn-latency/restore/`。
