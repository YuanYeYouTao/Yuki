"""List a saved connection's upstream model IDs without generating a reply."""

from yuki.admin.config_files import ConfigFileError
from yuki.admin.model_connections import SavedModelConnection
from yuki.admin.operations.models import ModelOperations
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.ops_facts import page_number, paged
from yuki.services.commands.results import Caller

DISCOVERY_FAILURES = {
    "authentication": "认证失败，请检查密钥或订阅登录状态",
    "rate_limit": "服务商限流，请稍后再查",
    "quota": "额度不足",
    "timeout": "查询超时",
    "protocol": "服务商返回的模型列表无法解析",
    "unavailable": "服务商暂时不可用",
    "configuration": "连接配置不完整",
    "unsupported": "服务商不提供模型列表，仍可手动填写模型 ID",
}


async def discover_models(operations: ModelOperations, caller: Caller, argument: str) -> str:
    parts = argument.split()
    if not 1 <= len(parts) <= 2:
        raise UsageProblem()
    name = parts[0]
    page = page_number(parts[1]) if len(parts) == 2 else 1
    try:
        result = await operations.discover(caller.person, SavedModelConnection(profile_id=name))
    except ConfigFileError as exc:
        if exc.category != "validation_error":
            raise
        raise UsageProblem(f"没有找到可读取的配置。用 {caller.prefix}model list 查看。") from None
    if reason := result.error_category:
        raise CommandRefused(f"model_discovery_{reason}", f"{name}：{DISCOVERY_FAILURES[reason]}。")
    if not result.models:
        return f"{name} 的服务商没有列出模型。"
    ids = [model["id"] for model in result.models]
    lines = paged(ids, f"{caller.prefix}model discover {name}", page)
    if not lines:
        raise UsageProblem(f"没有这一页。服务商列出了 {len(ids)} 个模型。")
    return "\n".join([f"{name} 的服务商列出了 {len(ids)} 个模型。本次查询未试连。", *lines])
