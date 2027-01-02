"""Native Gemini GenerateContent with lossless thought-signature replay."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from typing import Any
from urllib.parse import quote

import httpx

from yuki.domain.messages import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    CitationOrigin,
    FunctionCallOutput,
    ModelResponseStatus,
    NativeToolEvent,
    NativeToolStatus,
    NativeToolType,
    ProviderContinuation,
    ResponseCitation,
    ToolCall,
    ToolFunction,
)
from yuki.llm.base import (
    LLMError,
    LLMInvalidRequestError,
    LLMInvalidResponseError,
    LLMMalformedFunctionCallError,
    LLMQuotaExhaustedError,
    LLMUnsupportedFeatureError,
    ProviderModel,
)
from yuki.llm.json_http import JSONHTTPProvider
from yuki.llm.protocol_state import (
    checkpoint_items,
    integer,
    ordered_delta,
    tool_result_failed,
)
from yuki.llm.vendor_policy import ChatWireOptions, wire_options


class GeminiProvider(JSONHTTPProvider):
    provider_name = "gemini"
    protocol = "gemini"

    def __init__(self, *, options: ChatWireOptions | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.options = wire_options("gemini", options)

    @staticmethod
    def request_path(model: str) -> str:
        return f"models/{quote(model.removeprefix('models/'), safe='')}:generateContent"

    def _request_headers(self) -> dict[str, str]:
        return {**self._headers, **({"x-goog-api-key": self._api_key} if self._api_key else {})}

    def _decode(self, response: httpx.Response) -> tuple[Any, LLMError | None]:
        body, rejection = super()._decode(response)
        # GenerateContent reports depleted prepaid credits with 402. The same
        # RESOURCE_EXHAUSTED on 429 is a rate limit. A proxy's bare 402 is ambiguous.
        if response.status_code == 402 and rejection is not None:
            match body:
                case {"error": {"code": 402, "status": "RESOURCE_EXHAUSTED"}} if not body.get(
                    "candidates"
                ):
                    rejection = LLMQuotaExhaustedError(
                        str(rejection), diagnostics=rejection.diagnostics
                    )
        return body, rejection

    def _parse_models(self, payload: Any) -> list[ProviderModel]:
        if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            raise LLMInvalidResponseError("provider returned an invalid model list")
        result = []
        for item in payload["models"]:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise LLMInvalidResponseError("provider returned an invalid model identifier")
            name = item.get("displayName")
            model: ProviderModel = {"id": item["name"]}
            if isinstance(name, str):
                model["display_name"] = name
            result.append(model)
        return result

    @staticmethod
    def _usage_diagnostics(payload: dict[str, Any]) -> dict[str, object]:
        usage = payload.get("usageMetadata")
        usage = usage if isinstance(usage, dict) else {}
        output = integer(usage.get("candidatesTokenCount"))
        thinking = integer(usage.get("thoughtsTokenCount"))
        return {
            "usage": {
                "prompt_tokens": integer(usage.get("promptTokenCount")),
                "completion_tokens": output + (thinking or 0) if output is not None else None,
                "reasoning_tokens": thinking,
                "total_tokens": integer(usage.get("totalTokenCount")),
                "cached_prompt_tokens": integer(usage.get("cachedContentTokenCount")),
            }
        }

    @staticmethod
    def _confirmed_malformed_local_call(
        payload: dict[str, Any], candidate: dict[str, Any], request: ChatRequest
    ) -> bool:
        # A native tool could have run even when its response was lost. Only
        # classify the explicit empty local-call marker, never infer no effects
        # from a malformed/unknown block or recover provider safety failures.
        if request.native_tools or "error" in payload or payload.get("promptFeedback"):
            return False
        if set(payload) - {
            "candidates",
            "usageMetadata",
            "responseId",
            "modelVersion",
            "promptFeedback",
        }:
            return False
        if set(candidate) - {"content", "finishReason", "index", "finishMessage", "safetyRatings"}:
            return False
        if "index" in candidate and (
            type(candidate["index"]) is not int or candidate["index"] != 0
        ):
            return False
        ratings = candidate.get("safetyRatings", [])
        if not isinstance(ratings, list) or any(
            not isinstance(rating, dict) or rating.get("blocked") for rating in ratings
        ):
            return False
        content = candidate.get("content")
        if (
            not isinstance(content, dict)
            or set(content) - {"role", "parts"}
            or content.get("role", "model") != "model"
            or not isinstance(content.get("parts"), list)
        ):
            return False
        return all(
            isinstance(part, dict)
            and set(part) == {"text"}
            and isinstance(part["text"], str)
            and not part["text"].strip()
            for part in content["parts"]
        )

    def _message(self, message: ChatMessage) -> dict[str, Any]:
        if message.response_item is not None:
            raise LLMInvalidRequestError("opaque history requires its original protocol")
        parts: list[dict[str, Any]] = [
            {"inlineData": {"mimeType": "video/mp4", "data": video.base64}}
            for video in message.videos
        ]
        if message.content:
            parts.append({"text": message.content})
        if message.images:
            if message.role != "user":
                raise LLMInvalidRequestError("images must be attached to a user message")
            resolution = self.options.tool_image_media_resolution
            for image in message.pictures:
                prefix, data = image.data_url.split(",", 1)
                part: dict[str, Any] = {
                    "inlineData": {"mimeType": prefix[5:].split(";")[0], "data": data}
                }
                if image.source == "tool" and resolution:
                    part["mediaResolution"] = {"level": f"MEDIA_RESOLUTION_{resolution.upper()}"}
                parts.append(part)
        for call in message.tool_calls:
            try:
                arguments = json.loads(call.function.arguments)
            except ValueError as exc:
                raise LLMInvalidRequestError("invalid local tool arguments") from exc
            parts.append(
                {
                    "functionCall": {
                        "name": call.function.name,
                        "args": arguments,
                        "id": call.id,
                    }
                }
            )
        return {"role": "model" if message.role == "assistant" else "user", "parts": parts}

    @staticmethod
    def _index_calls(message: dict[str, Any], calls: dict[str, dict[str, Any]]) -> None:
        ids = iter(message.get("_call_ids", ()))
        current: dict[str, dict[str, Any]] = {}
        for part in message.get("parts", ()):
            call = part.get("functionCall")
            if isinstance(call, dict):
                local_id = next(ids, call.get("id"))
                if isinstance(local_id, str):
                    current.setdefault(local_id, call)
        # Like the original reverse history lookup: latest message wins, while
        # the first matching call within that message retains its native fields.
        calls.update(current)

    def _result(self, item: FunctionCallOutput, calls: dict[str, dict[str, Any]]) -> dict[str, Any]:
        call = calls.get(item.call_id)
        if call is None:
            raise LLMInvalidRequestError("Gemini tool receipt has no matching call")
        result: dict[str, Any] = {
            "name": call["name"],
            "response": {"error" if tool_result_failed(item.output) else "output": item.output},
        }
        if call.get("id"):
            result["id"] = call["id"]
        return {"role": "user", "parts": [{"functionResponse": result}]}

    def _tail(self, request: ChatRequest, calls: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        tail = checkpoint_items(request, self.protocol)
        for message in tail:
            self._index_calls(message, calls)
        for item in ordered_delta(request):
            wire = (
                self._result(item, calls)
                if isinstance(item, FunctionCallOutput)
                else self._message(item)
            )
            tail.append(wire)
            self._index_calls(wire, calls)
        return tail

    def _build_payload(self, request: ChatRequest) -> dict[str, Any]:  # noqa: C901, PLR0912
        if any(tool.type is not NativeToolType.WEB_SEARCH for tool in request.native_tools):
            raise LLMUnsupportedFeatureError("unsupported Gemini native tool")
        system: list[dict[str, Any]] = []
        contents: list[dict[str, Any]] = []
        calls: dict[str, dict[str, Any]] = {}
        for message in request.messages:
            if message.role in {"system", "developer"} and not contents:
                system.append({"text": message.content or ""})
            elif message.role == "tool":
                contents.append(
                    self._result(
                        FunctionCallOutput(
                            call_id=message.tool_call_id or "",
                            output=message.content or "",
                        ),
                        calls,
                    )
                )
            else:
                wire = self._message(message)
                contents.append(wire)
                self._index_calls(wire, calls)
        contents.extend(self._tail(request, calls))
        # Parallel receipts belong to one user turn, in the original call order.
        combined: list[dict[str, Any]] = []
        for item in contents:
            if combined and item["role"] == combined[-1]["role"] == "user":
                combined[-1]["parts"].extend(deepcopy(item["parts"]))
            else:
                combined.append(deepcopy(item))
        contents = combined
        config: dict[str, Any] = {}
        if request.max_output_tokens is not None:
            config["maxOutputTokens"] = request.max_output_tokens
        if request.thinking_enabled:
            if self.options.reasoning == "budget":
                config["thinkingConfig"] = {"thinkingBudget": self.options.thinking_budget_tokens}
            elif self.options.reasoning == "gemini" and request.reasoning_effort is not None:
                config["thinkingConfig"] = {
                    "thinkingLevel": request.reasoning_effort.value,
                }
            elif self.options.reasoning != "gemini":
                raise LLMUnsupportedFeatureError("Gemini requires thinking level or budget")
        if self.options.send_temperature and request.temperature is not None:
            config["temperature"] = request.temperature
        if request.response_format is not None:
            spec = request.response_format
            schema_spec = spec.get("json_schema")
            config["responseMimeType"] = "application/json"
            if spec.get("type") == "json_schema" and isinstance(schema_spec, dict):
                config["responseJsonSchema"] = schema_spec["schema"]
            elif spec.get("type") != "json_object":
                raise LLMUnsupportedFeatureError("unsupported Gemini structured format")
        payload: dict[str, Any] = {
            "contents": [
                {k: deepcopy(v) for k, v in item.items() if not k.startswith("_")}
                for item in contents
            ],
            "generationConfig": config,
        }
        if system:
            payload["systemInstruction"] = {"parts": system}
        if request.tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": tool.name,
                            "description": tool.description,
                            "parametersJsonSchema": tool.parameters,
                        }
                        for tool in request.tools
                    ]
                }
            ]
            choice = request.tool_choice or "auto"
            mode = "AUTO" if choice == "auto" else "NONE" if choice == "none" else "ANY"
            function_config: dict[str, Any] = {"mode": mode}
            if choice not in {"auto", "none", "required"}:
                function_config["allowedFunctionNames"] = [choice]
            payload["toolConfig"] = {"functionCallingConfig": function_config}
        if request.native_tools:
            payload.setdefault("tools", []).append({"googleSearch": {}})
            payload.setdefault("toolConfig", {})["includeServerSideToolInvocations"] = True
            function_config = payload["toolConfig"].get("functionCallingConfig")
            if isinstance(function_config, dict) and function_config.get("mode") == "AUTO":
                # Tool context circulation rejects AUTO for Gemini 3 tool combinations.
                function_config["mode"] = "VALIDATED"
        return payload

    def _parse(self, response: httpx.Response, request: ChatRequest, payload: Any) -> ChatResponse:  # noqa: C901, PLR0912
        if not isinstance(payload, dict):
            raise LLMInvalidResponseError("Gemini returned invalid response")
        candidates = payload.get("candidates")
        if (
            not isinstance(candidates, list)
            or len(candidates) != 1
            or not isinstance(candidates[0], dict)
        ):
            raise LLMInvalidResponseError(
                "Gemini returned no unique candidate",
                diagnostics=self._usage_diagnostics(payload),
            )
        candidate = candidates[0]
        if candidate.get("finishReason") == "MALFORMED_FUNCTION_CALL" and (
            self._confirmed_malformed_local_call(payload, candidate, request)
        ):
            raise LLMMalformedFunctionCallError(
                "Gemini rejected a malformed local function call",
                diagnostics=self._usage_diagnostics(payload),
            )
        if candidate.get("finishReason") not in {"STOP", "MAX_TOKENS"}:
            raise LLMInvalidResponseError(
                "Gemini response was blocked or not completed",
                diagnostics=self._usage_diagnostics(payload),
            )
        truncated = candidate.get("finishReason") == "MAX_TOKENS"
        content = candidate.get("content")
        # A finished turn with nothing left to say (e.g. after `send`) omits its parts.
        if content is None or (isinstance(content, dict) and "parts" not in content):
            content = {"role": "model", "parts": []}
        if not isinstance(content, dict) or not isinstance(content.get("parts"), list):
            raise LLMInvalidResponseError(
                "Gemini returned invalid parts",
                diagnostics=self._usage_diagnostics(payload),
            )
        texts: list[str] = []
        thoughts: list[str] = []
        calls: list[ToolCall] = []
        call_ids: list[str] = []
        native_events: list[NativeToolEvent] = []
        search_queries: dict[str, str] = {}
        prior_calls: dict[str, dict[str, Any]] = {}
        for message in request.messages:
            if message.tool_calls:
                self._index_calls(self._message(message), prior_calls)
        tail = self._tail(request, prior_calls)
        seed = hashlib.sha256(response.content + str(len(tail)).encode()).hexdigest()[:20]
        for index, part in enumerate(content["parts"]):
            if not isinstance(part, dict):
                raise LLMInvalidResponseError("invalid Gemini content part")
            if not any(key in part for key in ("text", "functionCall", "toolCall", "toolResponse")):
                raise LLMInvalidResponseError("unsupported Gemini content part")
            if isinstance(part.get("text"), str):
                (thoughts if part.get("thought") else texts).append(part["text"])
            call = part.get("functionCall")
            if call is not None:
                if (
                    not isinstance(call, dict)
                    or not isinstance(call.get("name"), str)
                    or not call["name"]
                ):
                    raise LLMInvalidResponseError("invalid Gemini function call")
                args = call.get("args", {})
                if not isinstance(args, dict):
                    raise LLMInvalidResponseError("invalid Gemini function arguments")
                call_id = call.get("id") or f"gemini_{seed}_{index}"
                if not isinstance(call_id, str):
                    raise LLMInvalidResponseError("invalid Gemini function ID")
                call_ids.append(call_id)
                calls.append(
                    ToolCall(
                        id=call_id,
                        function=ToolFunction(
                            name=call["name"],
                            arguments=json.dumps(args, ensure_ascii=False),
                        ),
                    )
                )
            server_call = part.get("toolCall")
            if server_call is not None:
                if not request.native_tools or not isinstance(server_call, dict):
                    raise LLMInvalidResponseError("unexpected Gemini server tool call")
                if server_call.get("toolType") not in {"GOOGLE_SEARCH", "GOOGLE_SEARCH_WEB"}:
                    raise LLMInvalidResponseError("unsupported Gemini server tool call")
                call_id = server_call.get("id")
                if not isinstance(call_id, str) or not call_id:
                    raise LLMInvalidResponseError("Gemini server tool call has no id")
                args = server_call.get("args")
                queries = args.get("queries") if isinstance(args, dict) else None
                search_queries[call_id] = (
                    queries[0]
                    if isinstance(queries, list) and queries and isinstance(queries[0], str)
                    else ""
                )
            server_result = part.get("toolResponse")
            if server_result is not None:
                if not request.native_tools or not isinstance(server_result, dict):
                    raise LLMInvalidResponseError("unexpected Gemini server tool result")
                call_id = server_result.get("id")
                if not isinstance(call_id, str) or call_id not in search_queries:
                    raise LLMInvalidResponseError("Gemini server tool result has no matching call")
                native_events.append(
                    NativeToolEvent(
                        tool_type=NativeToolType.WEB_SEARCH,
                        call_id=call_id,
                        status=NativeToolStatus.COMPLETED,
                        action_type="search",
                        query=search_queries[call_id],
                    )
                )
        duplicate_call_ids = len(set(call_ids)) != len(call_ids)
        if duplicate_call_ids and not (native_events or request.native_tools):
            raise LLMInvalidResponseError("duplicate Gemini function IDs")
        text = "".join(texts)
        if content["parts"]:
            tail.append(
                {"role": "model", "parts": deepcopy(content["parts"]), "_call_ids": call_ids}
            )
        usage = payload.get("usageMetadata")
        usage = usage if isinstance(usage, dict) else {}
        grounding = candidate.get("groundingMetadata")
        grounding = grounding if isinstance(grounding, dict) else {}
        queries = grounding.get("webSearchQueries")
        queries = (
            [value for value in queries if isinstance(value, str)]
            if isinstance(queries, list)
            else []
        )
        chunks = grounding.get("groundingChunks")
        chunks = chunks if isinstance(chunks, list) else []
        citations: list[ResponseCitation] = []
        for chunk in chunks:
            web = chunk.get("web") if isinstance(chunk, dict) else None
            if not isinstance(web, dict):
                continue
            url = web.get("uri")
            if isinstance(url, str) and url.startswith(("https://", "http://")):
                title = web.get("title")
                citations.append(
                    ResponseCitation(
                        url=url,
                        title=title if isinstance(title, str) else "",
                        origin=CitationOrigin.ANNOTATION,
                    )
                )
        if request.native_tools and (queries or citations) and not native_events:
            native_events.append(
                NativeToolEvent(
                    tool_type=NativeToolType.WEB_SEARCH,
                    call_id=f"gemini-search-{seed}",
                    status=NativeToolStatus.COMPLETED,
                    action_type="search",
                    query=queries[0] if queries else "",
                ),
            )
        output = integer(usage.get("candidatesTokenCount"))
        thinking = integer(usage.get("thoughtsTokenCount"))
        return ChatResponse(
            content=text,
            latency_seconds=0,
            provider_request_id=payload.get("responseId")
            if isinstance(payload.get("responseId"), str)
            else None,
            reasoning_content="\n".join(thoughts) or None,
            tool_calls=() if duplicate_call_ids else tuple(calls),
            prompt_tokens=integer(usage.get("promptTokenCount")),
            completion_tokens=output + (thinking or 0) if output is not None else None,
            total_tokens=integer(usage.get("totalTokenCount")),
            reasoning_tokens=thinking,
            cached_prompt_tokens=integer(usage.get("cachedContentTokenCount")),
            native_tool_events=tuple(native_events),
            citations=tuple(citations),
            status=ModelResponseStatus.INCOMPLETE
            if duplicate_call_ids or truncated
            else ModelResponseStatus.COMPLETED,
            incomplete_reason="duplicate_tool_call_id"
            if duplicate_call_ids
            else "max_output_tokens"
            if truncated
            else None,
            continuation=ProviderContinuation(
                provider=self.provider_name,
                protocol=self.protocol,
                payload=tuple(tail),
            ),
        )
