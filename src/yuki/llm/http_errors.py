"""Protocol-independent HTTP failures with bounded, non-content diagnostics."""

from __future__ import annotations

import hashlib
import math
import re
from datetime import UTC, datetime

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

# OpenAI-compatible services and Zhipu name the missing model by code.
_MODEL_CODES = frozenset({"model_not_found", "1211"})


def _names_missing_model(status: int, body: object) -> bool:
    if status not in {400, 404} or not isinstance(body, dict):
        return False
    error = body.get("error")
    return isinstance(error, dict) and str(error.get("code")) in _MODEL_CODES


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
    if header := response.headers.get("retry-after"):
        delay = _retry_delay(header)
        if delay is not None:
            details["retry_after_seconds"] = delay
    return details


def _retry_delay(value: str) -> float | None:
    """RFC 9110 §§ 5.6.7, 10.2.3: delay-seconds or one of the three HTTP dates."""
    value = value.strip(" \t")
    if value.isascii() and value.isdecimal():
        delay = float(value)
        return delay if math.isfinite(delay) else None
    for syntax in (
        "%a, %d %b %Y %H:%M:%S GMT",
        "%A, %d-%b-%y %H:%M:%S GMT",
        "%a %b %d %H:%M:%S %Y",
    ):
        try:
            date = datetime.strptime(value, syntax).replace(tzinfo=UTC)
        except ValueError:
            continue
        return max(0.0, (date - datetime.now(UTC)).total_seconds())
    return None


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
