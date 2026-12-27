"""The next drawing's connection, without probing, charging or revealing credentials."""

from yuki.drawing.providers import request_model
from yuki.model_runtime.executor import TaskModelExecutor
from yuki.model_runtime.models import ModelTask


def image_status(executor: TaskModelExecutor) -> dict[str, object]:
    catalog = executor.router.catalog
    resolved = executor.image_route()
    route = catalog.routes.get(ModelTask.IMAGE_GENERATION)
    # Without an explicit chain the other keys are not fallbacks. Draw picks the
    # first eligible one, subject to how many reference images the user supplies.
    selected = resolved.connections if route else resolved.connections[:1]
    usable = {item.profile.id: item for item in selected}
    first = next(iter(usable), None)
    names = route.chain if route else tuple(usable)
    chain = []
    for name in names:
        connection = usable.get(name)
        model = catalog.public_model(name) if route else usable[name].profile.model
        if connection:
            status = "configured" if connection.api_key else "without_key"
        else:
            status = "subscription" if catalog.profiles[name].oauth_account else "missing_key"
        row: dict[str, object] = {"profile": name, "model": model, "status": status}
        profile = connection.profile if connection else catalog.profiles[name]
        edit = profile.image_edit_model
        if connection and model != "env":
            edit = request_model(connection, editing=True)
        if edit and edit != model:
            row["edit_model"] = edit
        if profile.image_aspect:
            row["aspect"] = profile.image_aspect
            if connection and not connection.defaults.edit_aspect:
                row["edit_aspect_supported"] = False
        if profile.image_format:
            row["format"] = profile.image_format
            if connection and profile.image_format not in connection.defaults.formats:
                row["format_supported"] = False
        chain.append(row)
    result: dict[str, object] = {
        "mode": "explicit" if route else "auto",
        "profile": first,
        "model": next((row["model"] for row in chain if row["profile"] == first), None),
        "chain": chain,
    }
    if not first:
        result["reason"] = (
            "指定的画图连接不可用，请检查 API 密钥。订阅不能画图。"
            if route
            else "没有可自动选择的画图连接，请配置支持画图的 API 密钥。"
        )
    return result
