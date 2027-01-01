# Plugin Manifest v1

每个插件根目录必须有 UTF-8 `plugin.toml`，目录名必须等于 `id`。

## 完整语法

```toml
id = "com.example.weather"
name = "Weather"
version = "0.1.0"
description = "天气查询和提醒插件"
entrypoint = "weather_plugin:WeatherPlugin"
plugin_api = "10.0"
yuki_requires = ">=4.0.0,<5.0"

permissions = [
  "message.current.read",
  "agent.run",
  "network.http.allowlisted",
  "tool.register",
]

[network]
allowed_hosts = ["api.weather.example"]

[limits]
background_tasks = 2
http_concurrency = 4
storage_mb = 50
```

## 顶层字段

| 字段 | 规则 |
|---|---|
| `id` | 1–128 字符，仅小写字母、数字、点和连字符；推荐反向域名 |
| `name` | 1–128 字符 |
| `version` | 有效 PEP 440 版本 |
| `description` | 1–1000 字符 |
| `entrypoint` | `module.path:Symbol`，模块必须位于插件根目录内 |
| `plugin_api` | `MAJOR.MINOR`；当前为 `10.0`。同 major 可加载不高于 Host minor 的合同；更高 minor 或不同 major 需升级/迁移 |
| `yuki_requires` | PEP 440 Specifier，例如 `>=4.0.0,<5.0` |
| `permissions` | 去重后的已知权限列表；未知值拒绝加载 |

保留命名空间包括 `yuki`、`core` 和 `system`，也不能使用这些前缀冒充核心插件。

## `network`

`allowed_hosts` 最多 128 个，只能填写精确公共主机名，不能含 scheme、端口、路径、通配符、用户信息或查询串。`localhost`、`.local`、`.internal`、`.lan`、非全局 IP 均拒绝。填写此表时必须声明 `network.http.allowlisted` 或 `network.http.unrestricted`。

## `limits`

| 字段 | 默认 | 范围 |
|---|---:|---:|
| `background_tasks` | `0` | 0–64 |
| `http_concurrency` | `1` | 1–64 |
| `storage_mb` | `10` | 1–10240 |

Host 还会使用部署级全局上限取更小值；Manifest 不能扩大 Host 配置。

## 哈希与重新批准

批准同时绑定规范化清单与插件目录的 Python 源码。现有 `manifest_hash` 字段保存这一版本的 SHA-256，输入包含完整清单、每个模块相对插件根目录的路径和原始字节摘要。文件顺序、部署绝对路径和修改时间不影响结果。

- 发现时读取插件目录下每个 `.py` 的相对路径和内容，包括入口、相邻模块、子目录里的辅助脚本和 Python 测试。跳过隐藏子目录、目录软链接和由 `pyvenv.cfg` 标识的虚拟环境。源文件须在插件根目录内。说明文件和字节码缓存不参与计算。
- 发现不执行插件。Host 从批准时核对的源码快照装载入口和包内相对导入的模块，延迟导入也使用这份快照。插件自行读盘、按文件路径动态装载、外部依赖和数据文件仍由部署方管理。即使文件参与了批准计算，同进程插件也能主动读到磁盘上的变化。更新前请停用插件，使用只读部署目录，避免运行时改写。
- 发现或重启时，清单、Python 内容或相对路径的变化会使插件回到 `pending_approval`。只有清单摘要的旧批准也需重新审阅和启用。原配置、KV 与历史回执仍按原插件 ID 保存。

本地 `validate` 与服务上的 `inspect` 都返回 `manifest_hash`。确认两者相同且 `inspect` 的 `manifest_hash_matches` 为真。若需按这次检查对应的安装记录批准，在 `plugin approve` 上传 `--revision` 和 `inspect` 返回的数字版本。启用时可在 `plugin enable` 上传批准回执里的新 `revision`。安装记录已更新时需要先核对变动。

```bash
uv run yuki plugin validate plugins/com.example.weather
uv run yuki plugin inspect com.example.weather
```
