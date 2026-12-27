"""One plain wording for why a model did not answer, by error and by its stored name."""

from __future__ import annotations

from yuki.llm.base import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMEmptyResponseError,
    LLMError,
    LLMIncompleteResponseError,
    LLMInvalidRequestError,
    LLMInvalidResponseError,
    LLMModelUnavailableError,
    LLMQuotaExhaustedError,
    LLMRateLimitError,
    LLMTimeoutError,
    LLMUnavailableError,
    LLMUnsupportedFeatureError,
)

# A subclass stands before its base.
_WORDS: tuple[tuple[type[LLMError], str], ...] = (
    (LLMModelUnavailableError, "服务商说这个模型不存在，或这个密钥不能用它"),
    (LLMAuthenticationError, "认证失败，密钥无效或没有权限"),
    (LLMQuotaExhaustedError, "额度用完"),
    (LLMRateLimitError, "请求太频繁，服务商限流"),
    (LLMTimeoutError, "请求超时"),
    (LLMUnavailableError, "供应商暂时不可用"),
    (LLMConfigurationError, "配置不完整，例如没有填密钥"),
    (LLMInvalidRequestError, "服务商不接受这次请求的内容"),
    (LLMUnsupportedFeatureError, "这个模型不支持请求里的一项能力"),
    (LLMEmptyResponseError, "模型返回了空回答"),
    (LLMIncompleteResponseError, "模型的回答没有写完"),
    (LLMInvalidResponseError, "服务商返回的内容读不懂"),
)
_BY_NAME = {kind.__name__: words for kind, words in _WORDS} | {
    "ConnectError": "连不上服务商",
    "ConnectTimeout": "连不上服务商",
    "ReadTimeout": "请求超时",
    "ReadError": "回答传到一半断了",
    "RemoteProtocolError": "回答传到一半断了",
    "CancelledError": "没有等到结果就取消了",
}
_BY_STATUS = {
    401: LLMAuthenticationError,
    403: LLMAuthenticationError,
    404: LLMModelUnavailableError,
    429: LLMRateLimitError,
}


def failure_words(failure: BaseException) -> str | None:
    return next((words for kind, words in _WORDS if isinstance(failure, kind)), None)


def category_words(category: str) -> str:
    """The wording of a stored category: an error's class name or ``HTTP<status>``."""
    if category.startswith("HTTP") and category[4:].isdigit():
        status = int(category[4:])
        kind = _BY_STATUS.get(status, LLMUnavailableError if status >= 500 else None)
        words = _BY_NAME[kind.__name__] if kind is not None else "服务商拒绝了请求"
        return f"{words}（HTTP {status}）"
    return _BY_NAME.get(category, category)
