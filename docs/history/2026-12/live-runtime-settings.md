# 运行设置与独立连接热更新

2026-12-30 · [#1012](https://github.com/YuanYeYouTao/Yuki/issues/1012) · 基线 `c9babb0a`

## 目标与盘点

超级管理员用自然语言交代需求。Yuki 自己发现管理命令，核对当前值，提交变更，并根据真实回执说明生效范围。是否补跑、改哪些用途、是否改聊天模型由本次委托和 Yuki 的选择决定。保留原工具合同、身份和授权来源，不为单项设置新增识别语句。

| 目录中的生效方式 | 变更前 | 变更后 |
| --- | ---: | ---: |
| 在线更新 | 55 | 148 |
| 仅后续写入或清理 | 2 | 2 |
| 下次启动 | 81 | 4 |
| 部署只读 | 4 | 4 |
| 仅确认密钥配置状态 | 7 | 7 |
| 总计 | 149 | 165 |

原有 77 项转为热更新。新增 16 项覆盖默认时区、新 Work 接纳、聊天前缀和别名、输入长度、群观察、重连补收、会话效果等待、自身记忆、事件清理，以及插件启停超时、后台任务数、失败停用次数、HTTP 超时和响应大小。目录中的 101 项直接影响进程级服务，其他热设置仍按群、人物或请求取快照。全局维护作业只读取全局参数，旧群和个人覆盖不再作为有效选项展示。历史记录留在原处。

另核对 Settings 的 207 个字段。路由、模型参数、独立连接、密钥与语义接话沿用模型管理。角色资料、平台、授权和部署设置各由原入口管理。未给仅影响废弃返回文本的 `max_output_characters` 添加开关。身份分类、受信任代码目录、网络与存储部署地址、进程入口和环境兼容项不自动变为聊天可写参数。

## 设计复审

1. **事实归属。** 服务配置按注册表映射回原字段。保存、撤销和回滚共同校验当前组合及下次启动组合。数据库外层提交后发布，保存点回滚不唤醒服务。旧重启记录按现声明读取。删除已加载的启动覆盖后，仍按环境原值显示待重启。
2. **请求与资源。** 长任务按下一次实际派发读预算。调低并发时已获准调用继续，调高时释放排队者。新批定时任务采用新租期，已领取的一页完整交付。服务开关及计时器唤醒原 worker。自省跨时区按当前本地日重新统计原请求。调节限流不清空滑动窗口。
3. **模型与密钥。** 写文件前准备新连接，未使用的旧配置不妨碍独立连接。切回环境配置前验证将要启用的服务。独立搜索连接按请求固定密钥，调整超时不能覆盖另一次保存的模式。向量切换后新索引挂载前用词法检索，旧查询只回填自己的缓存。图片缓存区分连接和思考选项。
4. **生效边界。** `plugins.enabled`、`plugins.directory` 在启动时决定加载哪些代码。`vision.base_url`、`asr.base_url` 单独修改会改变环境密钥的发送目标，仍须重启。可用模型管理整体切换独立连接。联网模式跨越 `disabled` 改变工具目录，同批模型设置等待重启。直接编辑磁盘文件没有在线回执。

## 验收与复现

在临时数据库、合成会话和回环 HTTP 服务上复现。没有消费生产额度、修改真实记忆或运行已有 Dream。

- Dream 测试先用 2 次预算得到一组成功、一组失败和一组延后，再把总额调到 3、4 并分别补跑。最后三组尝试次数为 1、2、1。调低预算时已发出的请求完成，余下两组延后。无待处理项的恢复不会重复购买常驻挑选。
- 两个并发写入分别提交联网模式和超时，两者都保留。密钥轮换前借出的搜索连接继续使用原密钥。切向量服务后在同进程核对索引、鉴权和实际维度。
- 覆盖无权限、缺凭据、非法环境回退、提交前回滚、调度中途改间隔、关闭再开启、重启载入和旧值撤销。手册检查使用真实的命令与配置目录。

本机最后三组回归覆盖核心流程 84 项、入口和兼容性 124 项、真实音频处理 7 项。其中 3 项手册检查重复，去重后 212 项通过。静态检查包括 Ruff、mypy 和两项导入约束。未运行 Linux 专用的故障设备验证或可选公网探测。

在仓库根目录运行下列命令复验核心流程。产物写入 `test-results/`，包括 `memory-live-settings-e2e.json`、`yuki-runtime-settings-e2e.json`、`config-integrity-e2e.json` 以及各连接的请求证据。当前合同见[管理 API](../../architecture/admin-api.md#全局与按范围配置)和[模型连接](../../architecture/model-providers.md)。

```sh
NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1 \
uv run --extra dev pytest -q --junitxml=test-results/runtime-settings.xml \
  tests/integration/test_yuki_runtime_settings_e2e.py \
  tests/integration/test_config_integrity_e2e.py \
  tests/integration/test_memory_live_settings_e2e.py \
  tests/integration/test_inbound_live_settings_e2e.py \
  tests/integration/test_media_settings_live_e2e.py \
  tests/integration/test_embedding_live_config_e2e.py \
  tests/integration/test_plugins_live_config_e2e.py \
  tests/integration/test_yuki_manage_schedule_e2e.py \
  tests/integration/test_provider_independent_routes_e2e.py \
  tests/integration/test_model_secrets_e2e.py \
  tests/integration/test_handbook_e2e.py \
  tests/unit/test_runtime_config_read_snapshot.py \
  tests/unit/test_automation_claim_paging.py
```
