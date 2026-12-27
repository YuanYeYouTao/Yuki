"""Two documented request shapes for pictures, and what each vendor's refusal means.

A request is sent once. Whatever cannot be told apart from an accepted request stays
unknown: several vendors bill a finished picture even when nobody received it.
"""

from __future__ import annotations

import base64
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from yuki.drawing.tools import ASPECTS
from yuki.model_runtime.image_routes import ImageConnection
from yuki.model_runtime.request_accounting import has_positive_usage

UNKNOWN = "draw_outcome_unknown"
DETAILS = {
    "content_refused": "画图服务按它的内容规则拒绝了，没有出图；换个说法或换个内容，不要原样再试",
    "quota_exhausted": "画图供应商的额度或余额用完了，没有出图；需要部署者充值或换 key",
    "rate_limited": "画图供应商限流，没有出图；过一会儿再画。一直这样可能是这个 key 的"
    "免费额度不含画图，请部署者检查",
    "provider_overloaded": "画图供应商暂时过载，没有出图；过一会儿再画",
    "provider_unreachable": "连不上画图供应商，请求没有发出去，没有出图",
    "model_unavailable": "这个供应商没有所配的画图模型，或这个 key 用不了它，没有出图；"
    "需要部署者检查 image_generation 的模型和地址",
    "model_not_activated": "画图模型还没有开通，没有出图；需要部署者到供应商控制台开通",
    "organization_unverified": "供应商要求先完成组织验证才能用这个画图模型，没有出图；"
    "需要部署者到供应商后台验证",
    "key_rejected": "画图供应商不接受这个 key，或它没有画图权限，没有出图；需要部署者检查",
    "request_refused": "画图供应商不接受这次请求，没有出图",
    "provider_failed": "画图供应商报错，没有拿到图",
    "no_image": "画图供应商回复了，但里面没有图片",
    UNKNOWN: "请求已经发出，但没有收到结果：可能没画，也可能已经画好并计费。"
    "程序不会重画；要不要再画一次，先告诉对方再决定",
}
# Certain that nothing was drawn, and another connection could still draw it.
NOT_DRAWN = frozenset(
    {
        "quota_exhausted",
        "rate_limited",
        "provider_overloaded",
        "provider_unreachable",
        "model_unavailable",
        "model_not_activated",
        "organization_unverified",
        "key_rejected",
    }
)
# Numeric codes are local to the provider that defined them.
_NUMERIC_CODES = {
    "zhipu": {
        "1113": "quota_exhausted",
        "1211": "model_unavailable",
        "1220": "model_not_activated",
        "1301": "content_refused",
    },
    "minimax": {
        "1008": "quota_exhausted",
        "1026": "content_refused",
        "1027": "content_refused",
        "2022": "model_unavailable",
        "2053": "quota_exhausted",
        "2067": "quota_exhausted",
        "2068": "model_not_activated",
    },
    "siliconflow": {"20012": "model_unavailable"},
}
_CODES = {
    "content_refused": {
        *("moderation_blocked", "content_policy_violation", "contentFilter", "refusal"),
        *("DataInspectionFailed", "data_inspection_failed"),
        *("InputTextSensitiveContentDetected", "InputImageSensitiveContentDetected"),
        "OutputImageSensitiveContentDetected",
    },
    "quota_exhausted": {
        *("insufficient_quota", "credit_balance_exhausted", "organization_spend_limit_exceeded"),
        *("project_spend_limit_exceeded", "api_key_spend_limit_exceeded", "openrouter_key_limit"),
        *("Arrearage", "AllocationQuota", "Throttling.AllocationQuota", "AccountOverdueError"),
        "QuotaExceeded",
    },
    "model_not_activated": {"AccessDenied.Unpurchased", "ModelNotOpen"},
    "model_unavailable": {
        *("model_not_found", "ModelNotFound", "DeploymentNotFound", "InvalidEndpointOrModel"),
    },
}
_STATUSES = {
    401: "key_rejected",
    402: "quota_exhausted",
    403: "key_rejected",
    404: "model_unavailable",
    408: UNKNOWN,
    429: "rate_limited",
    503: "provider_overloaded",
    # A gateway gave up waiting; the vendor behind it may have finished and billed.
    504: UNKNOWN,
    524: UNKNOWN,
    529: "provider_overloaded",
}
_GEMINI_REFUSALS = frozenset(
    {
        *("SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "RECITATION"),
        *("IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT", "IMAGE_RECITATION"),
    }
)


class DrawFailure(Exception):
    """How a drawing ended without a picture, in words Yuki can pass on."""

    def __init__(self, code: str, detail: str = "", *, category: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail or DETAILS[code]
        self.usage: dict[str, Any] = {}
        self.reported_cost: float | None = None
        # What the usage record names: the HTTP status when there was one.
        self.category = category or code

    @property
    def tokens(self) -> dict[str, int]:
        return _tokens(self.usage)

    @property
    def can_switch(self) -> bool:
        return (
            self.code in NOT_DRAWN
            and not has_positive_usage(self.usage)
            and not (self.reported_cost is not None and self.reported_cost > 0)
        )


@dataclass(frozen=True, slots=True)
class Picture:
    """One drawn picture: its bytes, or the short-lived address to fetch them from."""

    data: bytes = b""
    url: str = ""


@dataclass(frozen=True, slots=True)
class Drawing:
    pictures: tuple[Picture, ...]
    tokens: dict[str, int]
    # The vendor named pictures it could not draw beside the ones it did.
    missing: int = 0
    reported_cost: float | None = None


def request_model(connection: ImageConnection, *, editing: bool) -> str:
    defaults, model = connection.defaults, connection.profile.model
    if editing:
        if connection.profile.image_edit_model:
            return connection.profile.image_edit_model
        if defaults.edit_model and model == defaults.model:
            return defaults.edit_model
    return model


def _gemini_body(
    connection: ImageConnection,
    prompt: str,
    references: Sequence[str],
    image: dict[str, str],
    picture_format: str | None,
) -> dict[str, Any]:
    config: dict[str, Any] = {"responseModalities": ["TEXT", "IMAGE"]}
    if image:
        config["imageConfig"] = image
    if picture_format:
        config["responseFormat"] = {"image": {"mimeType": f"IMAGE_{picture_format.upper()}"}}
    parts: list[dict[str, Any]] = [{"text": prompt}]
    parts.extend(
        {"inlineData": {"mimeType": "image/jpeg", "data": item.partition(",")[2]}}
        for item in references
    )
    return {"contents": [{"role": "user", "parts": parts}], "generationConfig": config}


def _reference_field(shape: str, references: Sequence[str]) -> dict[str, Any]:
    if shape == "image":
        return {"image": list(references)}
    if shape == "input_references":
        return {shape: [{"type": "image_url", "image_url": {"url": item}} for item in references]}
    name, _, key = shape.partition(".")
    return {name: [{key: item} for item in references]}


def _build(
    client: httpx.AsyncClient,
    connection: ImageConnection,
    prompt: str,
    references: Sequence[str],
    aspect: str | None,
    picture_format: str | None,
) -> httpx.Request:
    """``references`` are JPEG data URLs in the order the prompt numbers them."""
    profile, defaults = connection.profile, connection.defaults
    model = request_model(connection, editing=bool(references))
    aspect = aspect or profile.image_aspect
    picture_format = picture_format or profile.image_format
    ratio = defaults.aspects[ASPECTS.index(aspect)] if aspect else defaults.default_aspect
    if references and not defaults.edit_aspect:
        ratio = ""
    fields = {defaults.aspect_field: ratio} if ratio else {}
    fields.update(defaults.fields)
    if model == defaults.model:
        fields.update(defaults.model_fields)
    chosen = picture_format if picture_format in defaults.formats else None
    headers = dict(profile.headers)
    timeout = httpx.Timeout(
        profile.timeout_seconds,
        connect=min(profile.connect_timeout_seconds, profile.timeout_seconds),
    )
    if defaults.adapter == "gemini":
        if connection.api_key:
            headers["x-goog-api-key"] = connection.api_key
        return client.build_request(
            "POST",
            f"{connection.base_url}models/{model}:generateContent",
            headers=headers,
            timeout=timeout,
            json=_gemini_body(connection, prompt, references, fields, chosen),
        )
    if connection.api_key:
        headers["Authorization"] = f"Bearer {connection.api_key}"
    body: dict[str, Any] = {"model": model, "prompt": prompt, **fields}
    if chosen:
        body["output_format"] = chosen
    url = connection.base_url + (defaults.edit_path if references else defaults.path)
    if references and defaults.references == "multipart":
        files = [
            ("image[]", (f"{number}.jpg", base64.b64decode(item.partition(",")[2]), "image/jpeg"))
            for number, item in enumerate(references, 1)
        ]
        return client.build_request(
            "POST", url, headers=headers, timeout=timeout, data=body, files=files
        )
    if references:
        body.update(_reference_field(defaults.references, references))
    return client.build_request("POST", url, headers=headers, timeout=timeout, json=body)


def _failure(status: int, error: dict[str, Any], provider: str) -> DrawFailure:
    """A timeout cannot establish a refusal, even if the gateway includes an error code."""
    if _STATUSES.get(status) == UNKNOWN:
        return DrawFailure(UNKNOWN, category=f"HTTP{status}")
    metadata = error.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    message = str(error.get("message") or "")
    codes = {
        str(value)
        for value in (
            *(error.get(key) for key in ("code", "type", "status")),
            *(metadata.get(key) for key in ("error_type", "limit_source")),
        )
        if isinstance(value, str | int)
    }
    if provider in {"doubao", "qwen"}:
        codes |= {code.partition(".")[0] for code in codes}
    category = f"HTTP{status}" if status >= 400 else ""
    numeric = _NUMERIC_CODES.get(provider, {}).get(str(error.get("code")))
    if numeric:
        return DrawFailure(numeric, category=category)
    for name, known in _CODES.items():
        if codes & known:
            return DrawFailure(name, category=category)
    name = _STATUSES.get(status, "provider_failed" if status >= 500 else "request_refused")
    detail = DETAILS[name]
    if message and name in {"provider_failed", "request_refused"}:
        detail += f"。供应商的说明：{message[:300]}"
    return DrawFailure(name, detail, category=category)


def _tokens(usage: dict[str, Any]) -> dict[str, int]:
    names = {
        "prompt_tokens": ("input_tokens", "prompt_tokens", "promptTokenCount"),
        "completion_tokens": ("output_tokens", "completion_tokens", "candidatesTokenCount"),
        "total_tokens": ("total_tokens", "totalTokenCount"),
    }
    return {
        name: usage[key]
        for name, keys in names.items()
        for key in keys
        if type(usage.get(key)) is int
    }


def _decoded(encoded: str) -> Picture:
    # Ark may write a data URL here instead of plain base64.
    try:
        return Picture(base64.b64decode(encoded.rpartition(",")[2], validate=True))
    except ValueError:
        return Picture()


def _gemini_pictures(payload: dict[str, Any]) -> tuple[list[Picture], int]:
    candidates = payload.get("candidates") or []
    pictures = [
        _decoded(part["inlineData"]["data"])
        for candidate in candidates
        for part in (candidate.get("content") or {}).get("parts") or ()
        if part.get("inlineData") and not part.get("thought")
    ]
    if not pictures and (
        (payload.get("promptFeedback") or {}).get("blockReason")
        or _GEMINI_REFUSALS.intersection(str(item.get("finishReason")) for item in candidates)
    ):
        raise DrawFailure("content_refused")
    return pictures, 0


def _image_pictures(payload: dict[str, Any], provider: str) -> tuple[list[Picture], int]:
    items = payload.get("data") or payload.get("images") or []
    pictures = [
        _decoded(item["b64_json"]) if item.get("b64_json") else Picture(url=str(item["url"]))
        for item in items
        if item.get("b64_json") or item.get("url")
    ]
    # A vendor may answer 200 and put the refusal where the picture would be.
    errors = [item["error"] for item in (*items, payload) if item.get("error")]
    if errors and not pictures:
        raise _failure(200, errors[0], provider)
    return pictures, len(errors)


def _pictures(
    status: int, payload: dict[str, Any], connection: ImageConnection
) -> tuple[list[Picture], int]:
    provider = connection.profile.provider.casefold()
    if status != 200:
        error = payload.get("error")
        if not isinstance(error, dict):  # xAI and SiliconFlow answer without a nested object
            error = {**payload, "message": error or payload.get("message")}
        raise _failure(status, error, provider)
    try:
        pictures, missing = (
            _gemini_pictures(payload)
            if connection.defaults.adapter == "gemini"
            else _image_pictures(payload, provider)
        )
    except (AttributeError, KeyError, TypeError) as exc:
        raise DrawFailure("no_image") from exc
    if not pictures:
        raise DrawFailure("no_image")
    return pictures, missing


async def request_drawing(
    client: httpx.AsyncClient,
    connection: ImageConnection,
    prompt: str,
    references: Sequence[str],
    aspect: str | None,
    picture_format: str | None,
) -> Drawing:
    request = _build(client, connection, prompt, references, aspect, picture_format)
    try:
        response = await client.send(request)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError, httpx.PoolTimeout) as exc:
        raise DrawFailure("provider_unreachable", category=type(exc).__name__) from exc
    except httpx.RequestError as exc:
        raise DrawFailure(UNKNOWN, category=type(exc).__name__) from exc
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    gemini = connection.defaults.adapter == "gemini"
    usage = payload.get("usageMetadata" if gemini else "usage")
    usage = usage if isinstance(usage, dict) else {}
    cost = usage.get("cost")
    reported = (
        cost if cost is not None and type(cost) in {float, int} and math.isfinite(cost) else None
    )
    try:
        pictures, missing = _pictures(response.status_code, payload, connection)
    except DrawFailure as exc:
        # A rejection or an empty result can still carry the vendor's usage receipt.
        exc.usage, exc.reported_cost = usage, reported
        raise
    return Drawing(tuple(pictures), _tokens(usage), missing, reported)
