# 10 分钟创建第一个插件

以下命令均在 Yuki 仓库根目录执行，Python 必须为 3.12。

## 1. 建立目录

```bash
mkdir -p plugins/com.example.hello
```

目录名必须和 Manifest 的 `id` 完全相同。

## 2. 写 `plugin.toml`

```toml
id = "com.example.hello"
name = "Hello"
version = "0.1.0"
description = "最小 Hello 插件"
entrypoint = "hello_plugin:HelloPlugin"
plugin_api = "10.0"
yuki_requires = ">=4.0.0,<5.0"
permissions = ["command.register"]

[limits]
background_tasks = 0
http_concurrency = 1
storage_mb = 10
```

## 3. 写插件

```python
from yuki_plugin_sdk.context import PluginContext
from yuki_plugin_sdk.models import PermissionLevel, StrictModel
from yuki_plugin_sdk.registrar import (
    CommandMetadata,
    CommandRegistration,
    PluginRegistrar,
)
from yuki_plugin_sdk.results import CommandResult


class HelloArguments(StrictModel):
    name: str = "世界"


class HelloPlugin:
    async def register(self, registrar: PluginRegistrar) -> None:
        async def hello(arguments: HelloArguments) -> CommandResult:
            return CommandResult(text=f"你好，{arguments.name}！")

        registrar.register_command(
            CommandRegistration(
                metadata=CommandMetadata(
                    name="hello",
                    description="确定性问候",
                    permission=PermissionLevel.USER,
                ),
                argument_model=HelloArguments,
                handler=hello,
            )
        )

    async def start(self, context: PluginContext) -> None:
        context.logger.info("hello plugin started")

    async def stop(self) -> None:
        pass
```

保存为 `plugins/com.example.hello/hello_plugin.py`。三个生命周期方法都必须是 `async def`。

## 4. 校验与测试

```bash
uv sync --frozen --extra dev
uv run yuki plugin validate plugins/com.example.hello
uv run yuki plugin test plugins/com.example.hello
```

也可以在 pytest 中使用测试 SDK：

```python
from pathlib import Path
from yuki_plugin_sdk.testing import run_plugin_contract_tests


async def test_contract() -> None:
    report = await run_plugin_contract_tests(Path("plugins/com.example.hello"))
    assert report.passed, report.error_category
```

## 5. 启用并批准

`.env`：

```dotenv
PLUGIN_SYSTEM_ENABLED=true
PLUGIN_DIRECTORY=plugins
```

启动 Host 后，使用服务器声明的 operator 凭据管理在线插件。通过环境注入
`YUKI_CONTROL_CREDENTIAL`，`ADMIN_API_URL` 指向运行中的 Bot HTTP 服务。
CLI 以 Bearer 逐次认证，读取最新 revision 后提交原请求；未知结果沿原请求号查询。
见[管理 API](../architecture/admin-api.md)。

审阅 `inspect` 的权限后显式批准：

```bash
uv run yuki plugin discover
uv run yuki plugin inspect com.example.hello
uv run yuki plugin approve com.example.hello --permission command.register
uv run yuki plugin enable com.example.hello
```

`approve` 不传 `--permission` 只批准空权限集合，不自动批准 Manifest 的全部请求。连接中断会保留并显示原请求编号；查原 Control 回执后再决定后续动作，不盲重发。`validate`、`test`、`docs` 仍可离线运行。`setup apply-pending` 在线时调用同一 Control 接口；仅在成功获取原应用排他锁后才进行停机 bootstrap。

批准绑定[清单与源码版本](manifest.md#哈希与重新批准)。只改代码也要重新发现、审阅、批准并启用。安装向导会显示本次选择的版本摘要。提交后再改代码，或仍有旧版只记录插件名的待应用选择时，请重新运行配置向导并明确批准当前版本。

Docker 部署默认把宿主的 `./plugins` 只读挂载到 `/app/plugins`：

```bash
docker compose up -d --no-deps --force-recreate bot
docker compose logs -f bot
```

## 下一步

先阅读 [权限](permissions.md) 和 [安全模型](security.md)，然后从 [Echo 示例](../../examples/plugins/com.example.echo/README.md) 复制完整结构。

当前合同见 [API 10.0 迁移](api-10.0-migration.md)；旧关系服务退役见 [API 3.4 迁移](api-3.4-migration.md)。
