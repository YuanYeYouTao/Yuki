# Plugin API 10.0 群聊评分退役

Host 10.0 在导入插件代码前拒绝 9.x 及更早的清单。旧插件先核对
[9.0 消息身份](api-9.0-migration.md)，再按本页更新。Yuki 产品版本与插件 API 独立。

## 删除旧接口

群聊自主提议只来自已启用的[语义参与控制器](../architecture/semantic-participation.md)。
控制器关闭或观察失败时不再调用本地评分。直接请求和普通群聊合并沿原入口处理。

- 删除对 `AdmissionSignal`、`AdmissionSignalContext`、`AdmissionSignalRegistration`、
  `AdmissionSignalProvider` 的引用及 `register_admission_signal` 注册。
- 从清单删除 `admission.signal.register`，从代码移除 `admission.signal.v1` 探测。
- 移除 `EventName.AUTONOMOUS_DECLINED`（`turn.autonomous_declined`）订阅。
  没有替代的评分接口或拒绝事件。现有 [Hook](api-reference/events.md) 仍只发送通知。
- 将清单改为 `plugin_api = "10.0"`，按实际产品依赖填写 `yuki_requires`。
  [Echo](../../examples/plugins/com.example.echo/plugin.toml) 和
  [Subscription Monitor](../../plugins/subscription-monitor/plugin.toml) 提供当前示例。
  独立安装的插件须逐个核对实际清单和源码，更新 Host 不会改写它们。

## 发现、批准与启动

升级前保存原安装目录、数据库、启用状态和已批准权限。先对受信任的插件离线运行
`uv run yuki plugin validate <path>`、`uv run yuki plugin test <path>`
及插件自带测试。契约测试覆盖注册、启动与停止。

当新 Host 发现不兼容的旧包时，已安装实例会变为 `invalid`，不导入旧代码。
即使只改版本声明，清单哈希也会变更。重新发现后状态为 `pending_approval`，
须由管理员核对新旧权限，逐项批准并启用。以仅请求命令注册权限的插件为例：

```bash
uv run yuki plugin discover
uv run yuki plugin inspect com.example.hello
uv run yuki plugin approve com.example.hello --permission command.register
uv run yuki plugin enable com.example.hello
uv run yuki plugin inspect com.example.hello
```

每项批准权限各写一个 `--permission`。不要把请求清单当作原批准记录。保持插件 ID
不变，核对原配置、私有存储和审计记录。后台服务还需核对原授权及实际运行状态。
[0186](../../migrations/versions/0186_retire_group_scoring.py) 只迁移当前群参与绑定并清理
已退役的运行配置覆盖。历史提议及执行回执保留原来源，旧权限审计不会授权新清单。

运行 `uv run pytest -q tests/integration/test_group_scoring_retirement_e2e.py`，
可在 `test-results/group-retirement/` 核对 `sdk.json` 的旧包拒载、待批准、重新启用及配置值，
并对照 `upgrade.json` 的原工作和回执。
