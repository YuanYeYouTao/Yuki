"""Protocol-independent HTTP failures with bounded, non-content diagnostics."""

from __future__ import annotations

import hashlib
import re

import httpx

from yuki.llm.base import (
    LLMAuthenticationError,
    LLMError,
    LLMInvalidRequestError,
    LLMModelUnavailableError,
    LLMQuotaExhaustedError,
    LLMRateLimitError,
    LLMUnavailableError,
    RetryableProviderError,
)

_IDENTIFIER = re.compile(r"[A-Za-z0-9_.\[\]-]{1,120}\Z")
# An exhausted quota, credit balance or ChatGPT plan limit: waiting does not help.
QUOTA_CODES = frozenset(
    {
        "insufficient_quota",
        "subscription_sharing_usage_limit_exceeded",
        "subscription_sharing_workplace_individual_usage_limit_exceeded",
    }
)

# "The model `x` does not exist", "Model Not Exist", "x is not a valid model ID", "模型不存在".
# At most the model's own name may stand between the noun and the verdict.
_MODEL_NAME = r"""(?:[`'"][^`'"]{1,120}[`'"]|[\w./:@-]*[\d./:@-][\w./:@-]*)?"""
_MODEL_MISSING = re.compile(
    rf"\bmodel\b[\s:]*{_MODEL_NAME}\s*"
    r"(?:does not exist|not exist|(?:is )?not found|is not available)"
    # The ChatGPT plan's wording for a model outside the plan.
    r"|\bmodel is not supported when using\b"
    r"|not a valid model\b|\binvalid model (?:id|name)\b"
    r"|\b(?:access to|access) (?:the )?(?:requested )?model\b"
    r"|模型[^，。,.]{0,60}(?:不存在|未找到)|(?:没有权限|无权)(?:访问|使用|调用)[^，。,.]{0,60}模型",
    re.IGNORECASE,
)
# OpenAI-compatible services and Zhipu name the missing model by code.
_MODEL_CODES = frozenset({"model_not_found", "1211"})


def _names_missing_model(status: int, body: object) -> bool:
    if status not in {400, 404} or not isinstance(body, dict):
        return False
    error = body.get("error")
    code, message = (
        (error.get("code"), error.get("message"))
        if isinstance(error, dict)
        else (None, body.get("detail"))
    )
    return str(code) in _MODEL_CODES or (
        isinstance(message, str) and _MODEL_MISSING.search(message) is not None
    )


def provider_error_details(response: httpx.Response, error: object) -> dict[str, object]:
    """Bounded identifiers of one provider error; never its message."""
    details: dict[str, object] = {
        "http_status": response.status_code,
        "body_sha256": hashlib.sha256(response.content).hexdigest(),
    }
    if isinstance(error, dict):
        for key in ("code", "type", "param"):
            value = error.get(key)
            if isinstance(value, str) and _IDENTIFIER.fullmatch(value):
                details[key] = value
    request_id = response.headers.get("x-request-id", "")
    if _IDENTIFIER.fullmatch(request_id):
        details["request_id"] = request_id
    return details


def check_provider_response(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    try:
        body = response.json()
    except ValueError:
        body = {}
    details = provider_error_details(
        response, body.get("error") if isinstance(body, dict) else None
    )
    try:
        delay = float(response.headers.get("retry-after", "0"))
        if 0 < delay <= 86400:
            details["retry_after_seconds"] = delay
    except ValueError:
        pass
    category = (
        # A gateway timeout may have reached the model and been billed: outcome unknown.
        LLMUnavailableError
        if response.status_code == 504
        else RetryableProviderError
        if response.status_code >= 500
        else LLMAuthenticationError
        if response.status_code in {401, 403}
        else LLMQuotaExhaustedError
        if response.status_code == 429
        and QUOTA_CODES.intersection((details.get("type"), details.get("code")))
        else LLMRateLimitError
        if response.status_code == 429
        else LLMModelUnavailableError
        if _names_missing_model(response.status_code, body)
        else LLMInvalidRequestError
        if response.status_code == 400
        else LLMError
    )
    raise category(
        f"provider rejected request with HTTP {response.status_code}", diagnostics=details
    )
