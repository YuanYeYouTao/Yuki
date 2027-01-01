"""OpenAI Responses on a ChatGPT plan: the same items, a narrower and streamed request."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from itertools import groupby
from typing import TYPE_CHECKING, Any

import httpx

from yuki.domain.messages import ChatMessage, ChatRequest
from yuki.execution_trace.phases import model_detail
from yuki.llm.base import (
    LLMAuthenticationError,
    LLMError,
    LLMInvalidRequestError,
    LLMInvalidResponseError,
    LLMModelUnavailableError,
    LLMQuotaExhaustedError,
    LLMRateLimitError,
    LLMUnavailableError,
    ProviderModel,
    RetryableProviderError,
)
from yuki.llm.http_errors import QUOTA_CODES, provider_error_details
from yuki.llm.json_http import _ObservedBody, _PreparedHTTP
from yuki.llm.openai_responses import OpenAIResponsesProvider
from yuki.runtime.work_activation import current_work_control

if TYPE_CHECKING:
    from yuki.model_runtime.oauth_accounts import OAuthAccounts

# The plan route takes functions only inside a namespace. The one constant name keeps
# the declaration stable, and a returned call carries it as a separate field.
TOOL_NAMESPACE = "yuki"
# OpenAI looks for a cached prefix only among requests with the same ``session-id``. All
# requests of the account name one, so chats and Works share what they have in common.
_SESSION = {"session-id": "yuki"}
# A turn without a reply leaves its line inside a run of lines. Runs up to this length stay
# as they are, so that line is found again; with a Work's blocks they fit the 21 places.
_SEPARATE_LINES = 8
_BEARER = "Bearer "
_TERMINAL = frozenset({"response.completed", "response.incomplete", "response.failed"})
# What a refusal inside a stream means, as the same code does before one.
_REFUSALS: dict[object, type[LLMError]] = {
    **dict.fromkeys(QUOTA_CODES, LLMQuotaExhaustedError),
    "rate_limit_exceeded": LLMRateLimitError,
    "model_not_found": LLMModelUnavailableError,
    "subscription_sharing_usage_unavailable": RetryableProviderError,
}


def _events(content: bytes, stream: _ObservedBody | None = None) -> Iterator[dict[str, Any]]:
    """Decode a whole server-sent event body; an unfinished last event is dropped."""
    data: list[str] = []
    end = 0
    lines = content.splitlines(keepends=True)
    if content.endswith((b"\r", b"\n")):
        lines.append(b"")
    for raw in lines:
        end += len(raw)
        line = raw.rstrip(b"\r\n").decode("utf-8")
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
        elif not line and data:
            text = "\n".join(data)
            data = []
            if text != "[DONE]":
                event = json.loads(text)
                if stream is not None and (
                    (event["type"].endswith(".delta") and event.get("delta"))
                    or event["type"] == "response.output_item.done"
                    or (event["type"] in _TERMINAL and event["response"].get("output"))
                ):
                    stream.mark_output(end)
                    stream = None
                yield event


def _cacheable(messages: tuple[ChatMessage, ...]) -> tuple[ChatMessage, ...]:
    """Order one turn so that later requests find the whole chat in the cache.

    OpenAI keeps a single prefix of each request, up to its last user message or tool
    result, and a later request looks for it at its own last 21 such places. The chat line
    of this turn therefore ends the prefix, exactly as later turns repeat it, and this
    turn's state follows as a developer message, which is no such place. The blocks of a
    Work stand between the chat and that line, so a Work reads all that chat turns stored.
    """
    current = next(
        (
            i
            for i, item in enumerate(messages)
            if item.chat_span and item.chat_span[0] < item.chat_span[1]
        ),
        None,
    )
    if current is None:
        return messages
    state: list[str] = []
    blocks: list[ChatMessage] = []
    for item in messages[:current]:
        if item.chat_span:
            content = item.content or ""
            state.append(content[: item.chat_span[0]].strip())
            if material := content[item.chat_span[1] :].strip():
                blocks.append(replace(item, content=material, chat_span=None))
    message = messages[current]
    assert message.chat_span is not None and message.content is not None
    start, end = message.chat_span
    state.append(message.content[:start].strip())
    line = replace(message, content=message.content[start:end])
    chat = _shortened((*(item for item in messages[:current] if not item.chat_span), line))
    ordered = [*chat[:-1], *blocks, chat[-1]]
    if material := message.content[end:].strip():
        ordered.append(ChatMessage("user", material))
    ordered.append(ChatMessage("developer", "\n\n".join(filter(None, state))))
    return (*ordered, *messages[current + 1 :])


def _shortened(chat: tuple[ChatMessage, ...]) -> list[ChatMessage]:
    """Join long runs of other members' lines, which would use up the 21 places."""
    result: list[ChatMessage] = []
    for plain, group in groupby(chat, key=lambda item: item.role == "user" and not item.images):
        run = list(group)
        if plain and len(run) > _SEPARATE_LINES:
            joined = "\n\n".join(item.content or "" for item in run[:-1])
            run = [ChatMessage("user", joined), run[-1]]
        result.extend(run)
    return result


class ChatGPTPlanProvider(OpenAIResponsesProvider):
    """Send one Responses request on the signed-in account and read its event stream.

    The stream is decoded once it has ended: Yuki consumes complete responses, and a
    cancelled request still closes the connection.
    """

    def __init__(self, *, accounts: OAuthAccounts, account: str, **kwargs: Any) -> None:
        super().__init__(api_key="", api_key_env="", **kwargs)
        self._accounts = accounts
        self._account = account

    def _request_headers(self) -> dict[str, str]:
        return {**super()._request_headers(), **_SESSION}

    async def _authorize(self, request: httpx.Request, *, model_request: bool = False) -> None:
        with model_detail("authorization"):
            token = await self._accounts.access_token(self._account, model_request=model_request)
        request.headers["Authorization"] = _BEARER + token

    async def _post(
        self, prepared: _PreparedHTTP, *, retry: bool = False
    ) -> tuple[httpx.Response, Any]:
        try:
            return await super()._post(prepared, retry=retry)
        except LLMAuthenticationError as exc:
            if exc.diagnostics.get("http_status") != 401 or exc.diagnostics.get(
                "rejection_reported_usage"
            ):
                raise
        # OpenAI may revoke a token before it expires. One refresh settles whether the
        # account is still signed in; a second refusal is final.
        refused = prepared.request.headers["Authorization"].removeprefix(_BEARER)
        with model_detail("authorization"):
            await self._accounts.access_token(self._account, rejected=refused)
        work = current_work_control.get()
        if work is not None:
            await work.reserve_request(auxiliary=True)
        return await super()._post(prepared, retry=True)

    def _convert_messages(
        self, messages: tuple[ChatMessage, ...], *, leading_instructions: bool = False
    ) -> tuple[str, list[dict[str, Any]]]:
        # Leading rules stay input too: instructions are placed after it and never cached.
        return super()._convert_messages(
            _cacheable(messages), leading_instructions=leading_instructions
        )

    def _build_payload(self, request: ChatRequest) -> dict[str, Any]:
        payload = super()._build_payload(request)
        payload["stream"] = True
        payload.pop("max_output_tokens", None)
        # System items are refused; developer is the same authority on this route.
        payload["input"] = [
            {**item, "role": "developer"} if item.get("role") == "system" else item
            for item in payload["input"]
        ]
        tools = payload.get("tools", [])
        functions = [tool for tool in tools if tool["type"] == "function"]
        if functions:
            payload["tools"] = [
                {
                    "type": "namespace",
                    "name": TOOL_NAMESPACE,
                    "description": "Tools of this assistant.",
                    "tools": functions,
                },
                *(tool for tool in tools if tool["type"] != "function"),
            ]
        return payload

    def _decode(self, response: httpx.Response) -> tuple[Any, LLMError | None]:
        """Keep the first terminal body but check the entire stream before accepting it."""
        if response.is_error:
            return super()._decode(response)
        started = False
        failure: dict[str, Any] | None = None
        body: dict[str, Any] | None = None
        items: list[dict[str, Any]] = []
        try:
            stream = response.stream if isinstance(response.stream, _ObservedBody) else None
            for event in _events(response.content, stream):
                kind = event["type"]
                started = started or kind == "response.output_item.added" or kind.endswith(".delta")
                if kind == "error":
                    failure = event.get("error") or event
                elif kind == "response.output_item.done":
                    started = True
                    items.append(event["item"])
                elif kind in _TERMINAL:
                    terminal = event["response"]
                    if kind == "response.failed":
                        # Refusals can omit output and still carry billable usage.
                        failure = terminal.get("error") or {}
                        started = started or bool(terminal.get("output"))
                        body = body or terminal
                    elif body is None:
                        # A hosted search can leave the terminal output empty.
                        started = True
                        body = {**terminal, "output": terminal["output"] or items}
                        items = []
        except (ValueError, KeyError, TypeError, AttributeError):
            return body or {}, LLMInvalidResponseError("provider returned an invalid event stream")
        if failure is None and body is not None:
            return body, None
        return body or {}, self._stream_error(response, failure, started)

    @staticmethod
    def _stream_error(
        response: httpx.Response, failure: dict[str, Any] | None, started: bool
    ) -> LLMError:
        details = provider_error_details(response, failure)
        category = _REFUSALS.get(details.get("code"))
        if category is None and details.get("type") == "invalid_request_error":
            # Only without a known code: OpenAI gives an exhausted plan this type as well.
            category = LLMInvalidRequestError
        if started or category is None:
            # Output was produced, or the outcome is unknown: never bought twice.
            return LLMUnavailableError("provider stream did not complete", diagnostics=details)
        return category("provider refused the request in its stream", diagnostics=details)

    def _parse_models(self, payload: Any) -> list[ProviderModel]:
        """The plan catalog has its own shape; hidden entries are not offered."""
        try:
            return [
                {"id": item["slug"], "display_name": item["display_name"]}
                for item in payload["models"]
                if item["visibility"] == "list"
            ]
        except (KeyError, TypeError) as exc:
            raise LLMInvalidResponseError("provider returned an invalid model list") from exc
