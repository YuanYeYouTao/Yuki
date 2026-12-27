"""E2E: the exact picture request of every provider, and what each one's errors mean.

The same application and vendor stub as ``test_draw_e2e``. The expected bodies are written
from each provider's own API reference, not from the code: a field a provider does not
document is an error or an ignored wish there, and some bill for it.

Failure cases, written before the code:
  P1  a provider is sent a field it does not document, or in another's shape;
  P2  the edit path, the reference field or the size values are those of another provider;
  P3  references are sent although the provider takes none, or fewer;
  P4  a vendor's own code for refusal, empty balance, missing activation or missing model is
      read by its HTTP status only and named wrongly;
  P5  a refusal inside an HTTP 200 passes as a picture or as an empty answer;
  P6  a model the operator named gets fields that only the default model documents.

``test-results/draw-e2e/provider-requests.json`` holds every request as sent, with pictures
shortened to ``<jpeg>``; ``provider-errors.json`` holds how every published error is read.
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any
from urllib.parse import urlsplit

import pytest
from tests.support.drawing_scene import (
    BLUE,
    GREEN,
    RED,
    RESULTS,
    drawing_scene,
    drawn,
    image_requests,
    picture,
    profile,
    save,
)
from tests.support.one_api_vendor import OneApiVendor

from yuki.model_runtime.provider_presets import PROVIDER_PRESETS

JPEG = "data:image/jpeg;base64,<jpeg>"
PROMPT = "一只猫"
EDIT_PROMPT = f"参考图按顺序：\n第1张：原图\n第2张：帽子\n\n{PROMPT}"
B64 = {"response_format": "b64_json"}


def _images(key: str) -> list[dict[str, str]]:
    return [{key: JPEG}, {key: JPEG}]


def _gemini(prompt: str, ratio: str, references: int = 0, **image: str) -> dict[str, Any]:
    part = {"inlineData": {"mimeType": "image/jpeg", "data": "<jpeg>"}}
    body: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": prompt}, *[part] * references]}],
        "generationConfig": {
            "responseModalities": ["TEXT", "IMAGE"],
            "imageConfig": {"aspectRatio": ratio, **image},
        },
    }
    return body


def _png(body: dict[str, Any]) -> dict[str, Any]:
    body["generationConfig"]["responseFormat"] = {"image": {"mimeType": "IMAGE_PNG"}}
    return body


# provider: (landscape PNG from text, portrait PNG from two references or None), as sent.
EXPECTED: dict[str, tuple[Any, Any]] = {
    "openai": (
        {
            "model": "gpt-image-2.6-flare",
            "prompt": PROMPT,
            "size": "1536x1024",
            "output_format": "png",
            "background": "opaque",
        },
        {
            "path": "images/edits",
            "model": "gpt-image-2.6-flare",
            "prompt": EDIT_PROMPT,
            "size": "1024x1536",
            "output_format": "png",
            "background": "opaque",
            "images": _images("image_url"),
        },
    ),
    "azure_openai": (
        {"model": "my-deployment", "prompt": PROMPT, "size": "1536x1024", "output_format": "png"},
        {
            "path": "images/edits",
            "multipart": {
                "model": "my-deployment",
                "prompt": EDIT_PROMPT,
                "size": "1024x1536",
                "output_format": "png",
                "image[]": ["1.jpg image/jpeg", "2.jpg image/jpeg"],
            },
        },
    ),
    "qwen": (
        {"model": "qwen-image-3.0-pro", "prompt": PROMPT, "size": "1536x1024", **B64},
        {
            "path": "images/generations",
            "model": "qwen-image-3.0-pro",
            "prompt": EDIT_PROMPT,
            "size": "1024x1536",
            **B64,
            "image": [JPEG, JPEG],
        },
    ),
    "zhipu": ({"model": "glm-image", "prompt": PROMPT, "size": "1568x1056"}, None),
    "doubao": (
        {
            "model": "doubao-seedream-5-5-261028",
            "prompt": PROMPT,
            "size": "2496x1664",
            "output_format": "png",
            "background": "opaque",
            **B64,
        },
        {
            "path": "images/generations",
            "model": "doubao-seedream-5-5-261028",
            "prompt": EDIT_PROMPT,
            "size": "1664x2496",
            "output_format": "png",
            "background": "opaque",
            **B64,
            "image": [JPEG, JPEG],
        },
    ),
    "minimax": (
        {
            "model": "MiniMax-H3-Image",
            "prompt": PROMPT,
            "aspect_ratio": "3:2",
            "area": "2K",
            "output_format": "png",
            **B64,
        },
        {
            "path": "images/edits",
            "model": "MiniMax-H3-Image",
            "prompt": EDIT_PROMPT,
            "aspect_ratio": "2:3",
            "area": "2K",
            "output_format": "png",
            **B64,
            "images": _images("image_url"),
        },
    ),
    "openrouter": (
        {
            "model": "openai/gpt-image-2.6-flare",
            "prompt": PROMPT,
            "aspect_ratio": "3:2",
            "output_format": "png",
            "background": "opaque",
        },
        {
            "path": "images/generations",
            "model": "openai/gpt-image-2.6-flare",
            "prompt": EDIT_PROMPT,
            "aspect_ratio": "2:3",
            "output_format": "png",
            "background": "opaque",
            "input_references": [{"type": "image_url", "image_url": {"url": JPEG}}] * 2,
        },
    ),
    "siliconflow": (
        {"model": "Qwen/Qwen-Image", "prompt": PROMPT, "image_size": "1584x1056"},
        {
            "path": "images/generations",
            "model": "Qwen/Qwen-Image-Edit-2509",
            "prompt": EDIT_PROMPT,
            "images": _images("url"),
        },
    ),
    "xai": (
        {"model": "grok-imagine-image-2.0", "prompt": PROMPT, "aspect_ratio": "3:2", **B64},
        {
            "path": "images/edits",
            "model": "grok-imagine-image-2.0",
            "prompt": EDIT_PROMPT,
            "aspect_ratio": "2:3",
            **B64,
            "images": _images("url"),
        },
    ),
    "gemini": (
        _png(_gemini(PROMPT, "3:2", background="OPAQUE")),
        {
            "path": "models/gemini-nano-banana-3:generateContent",
            **_png(_gemini(EDIT_PROMPT, "2:3", 2, background="OPAQUE")),
        },
    ),
    # Vertex and other hosts of the same protocol: no field that only Gemini's v1beta has.
    "vertex": (
        _gemini(PROMPT, "3:2"),
        {
            "path": "models/my-image-model:generateContent",
            **_gemini(EDIT_PROMPT, "2:3", 2),
        },
    ),
    # An OpenAI-style relay the operator named.
    "relay": (
        {"model": "my-image-model", "prompt": PROMPT, "size": "1536x1024"},
        {
            "path": "images/edits",
            "model": "my-image-model",
            "prompt": EDIT_PROMPT,
            "size": "1024x1536",
            "images": _images("image_url"),
        },
    ),
}
NAMED = {"azure_openai": "my-deployment", "vertex": "my-image-model", "relay": "my-image-model"}


def _profile(provider: str, vendor: OneApiVendor) -> dict[str, Any]:
    """The provider as its preset configures it, with only the host replaced."""
    if provider in {"vertex", "relay"}:
        native = provider == "vertex"
        return profile(
            vendor.origin + ("/v1/publishers/google" if native else "/v1"),
            "gemini" if native else "openai_compatible",
            protocol="gemini" if native else "chat_completions",
            model=NAMED[provider],
        )
    preset = next(item for item in PROVIDER_PRESETS if item.provider == provider)
    return profile(
        vendor.origin + (urlsplit(preset.default_base_url).path or "/openai/v1"),
        provider,
        protocol="gemini" if provider == "gemini" else "chat_completions",
        model=NAMED.get(provider, "chat-model"),
    )


def _readable(request: dict[str, Any], base: str) -> dict[str, Any]:
    body = request["body"]
    if "multipart" in body:
        parts: dict[str, Any] = {}
        for name, filename, kind, value in re.findall(
            r'name="([^"]+)"(?:; filename="([^"]+)"\r\nContent-Type: ([^\r]+))?\r\n\r\n(.*?)\r\n--',
            body["multipart"],
            re.DOTALL,
        ):
            if filename:
                parts.setdefault(name, []).append(f"{filename} {kind}")
            else:
                parts[name] = value.encode("latin-1").decode()
        body = {"multipart": parts}
    else:
        text = re.sub(r"(data:image/jpeg;base64,)[^\"]+", r"\1<jpeg>", json.dumps(body))
        body = json.loads(re.sub(r'("data": ")/9j/[^"]+', r"\1<jpeg>", text))
    return {"path": request["path"].removeprefix(base + "/"), **body}


@pytest.mark.parametrize("provider", list(EXPECTED))
async def test_each_provider_gets_its_own_documented_request(
    provider, database, tmp_path, monkeypatch
):
    encoded = base64.b64encode(picture(BLUE)).decode()
    answers = {
        "/images/generations": lambda _body: drawn(picture(BLUE)),
        "/images/edits": lambda _body: drawn(picture(BLUE)),
        ":generateContent": lambda _body: (
            200,
            {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"text": "draft", "thought": True},
                                {"inlineData": {"mimeType": "image/png", "data": encoded}},
                            ]
                        },
                    }
                ],
                "usageMetadata": {"promptTokenCount": 8, "totalTokenCount": 1300},
            },
        ),
    }
    expected_text, expected_edit = EXPECTED[provider]
    with OneApiVendor(answers) as vendor:
        main = _profile(provider, vendor)
        # A vendor's own default needs no route; a name only the operator knows does.
        route = ["main"] if provider in NAMED else None
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": main}, route=route, started=False
        ) as scene:
            scene.file("/workspace/a.png").write_bytes(picture(RED))
            scene.file("/workspace/b.webp").write_bytes(picture(GREEN, kind="WEBP"))
            text = await scene.draw(
                {"prompt": PROMPT, "aspect": "landscape", "format": "png"}, "text"
            )
            edit = await scene.draw(
                {
                    "prompt": PROMPT,
                    "aspect": "portrait",
                    "format": "png",
                    "references": [
                        {"what": "原图", "path": "/workspace/a.png"},
                        {"what": "帽子", "path": "/workspace/b.webp"},
                    ],
                },
                "edit",
            )
        base = urlsplit(main["base_url"]).path
        requests = [_readable(item, base) for item in image_requests(vendor)]
        keys = {item["authorization"] for item in image_requests(vendor)}
    path = RESULTS / "provider-requests.json"
    saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    saved[provider] = {"text": requests[0], "edit": requests[1] if len(requests) > 1 else None}
    save("provider-requests", saved)
    generate = {
        "path": f"models/{NAMED.get(provider, 'gemini-nano-banana-3')}:generateContent"
        if provider in {"gemini", "vertex"}
        else "images/generations"
    }
    assert requests[0] == {**generate, **expected_text}, provider  # P1 + P2 + P6
    assert text["seen"] == ["blue"]
    assert keys == {"draw-key-synthetic"} or keys == {"Bearer draw-key-synthetic"}
    if expected_edit is None:
        assert len(requests) == 1 and edit["error"] == "too_many_references", edit  # P3
    else:
        assert requests[1] == expected_edit, provider
        assert edit["seen"] == ["blue"]


def _error(answered: int, code: Any, message: str = "", **extra: Any) -> tuple[int, dict]:
    return answered, {"error": {"code": code, "message": message, **extra}}


# Published error answers, by provider: (answer, how it is read).
ERRORS: dict[str, dict[str, tuple[Any, str]]] = {
    "openai": {
        "refused": (
            _error(400, "moderation_blocked", type="image_generation_user_error"),
            "content_refused",
        ),
        "spend_limit": (_error(429, "project_spend_limit_exceeded"), "quota_exhausted"),
        "slow_down": (_error(429, "slow_down"), "rate_limited"),
        "no_model": (_error(404, "model_not_found"), "model_unavailable"),
    },
    "azure_openai": {
        "refused": (_error(400, "contentFilter"), "content_refused"),
        "no_deployment": (_error(404, "DeploymentNotFound"), "model_unavailable"),
    },
    "qwen": {
        "refused": (_error(400, "DataInspectionFailed"), "content_refused"),
        "arrears": (_error(400, "Arrearage"), "quota_exhausted"),
        "free_tier": (_error(403, "AllocationQuota.FreeTierOnly"), "quota_exhausted"),
        "not_bought": (_error(403, "AccessDenied.Unpurchased"), "model_not_activated"),
        "not_activated": (
            _error(400, "invalid_parameter_error", "The product is not activated, please check"),
            "request_refused",
        ),
        "rate": (_error(429, "Throttling.RateQuota"), "rate_limited"),
        "quota": (_error(429, "Throttling.AllocationQuota"), "quota_exhausted"),
    },
    "zhipu": {
        "refused": (_error(400, "1301"), "content_refused"),
        "arrears": (_error(429, "1113"), "quota_exhausted"),
        "rate": (_error(429, "1302"), "rate_limited"),
        "no_model": (_error(400, "1211"), "model_unavailable"),
        "no_access": (_error(403, "1220"), "model_not_activated"),
    },
    "doubao": {
        "refused_text": (
            _error(400, "InputTextSensitiveContentDetected.PolicyViolation"),
            "content_refused",
        ),
        "refused_output": (
            (200, {"data": [{"error": {"code": "OutputImageSensitiveContentDetected"}}]}),
            "content_refused",
        ),
        "overdue": (_error(403, "AccountOverdueError"), "quota_exhausted"),
        "rate": (_error(429, "ModelAccountIpmRateLimitExceeded"), "rate_limited"),
        "not_open": (_error(404, "ModelNotOpen"), "model_not_activated"),
        "no_model": (_error(404, "InvalidEndpointOrModel.NotFound"), "model_unavailable"),
    },
    "minimax": {
        "refused": (_error(422, "1026"), "content_refused"),
        "refused_in_200": (
            (200, {"data": [{"error": {"code": "1027", "message": "output is sensitive"}}]}),
            "content_refused",
        ),
        "code_in_message": (
            _error(422, "unprocessable", "input new_sensitive (1026)"),
            "request_refused",
        ),
        "balance": (_error(402, "1008"), "quota_exhausted"),
        "plan": (_error(402, "2068"), "model_not_activated"),
        "rate": (_error(429, "1002"), "rate_limited"),
    },
    "openrouter": {
        "refused": (
            _error(403, 403, metadata={"error_type": "content_policy_violation"}),
            "content_refused",
        ),
        "key_limit": (
            _error(403, 403, metadata={"limit_source": "openrouter_key_limit"}),
            "quota_exhausted",
        ),
        "credits": (_error(402, 402), "quota_exhausted"),
        "timeout": (_error(524, 524), "draw_outcome_unknown"),
        "overloaded": (_error(529, 529), "provider_overloaded"),
    },
    "siliconflow": {
        "no_model": (
            (400, {"code": 20012, "message": "Model does not exist"}),
            "model_unavailable",
        ),
        "arrears": ((402, {"code": 30001, "message": "balance"}), "quota_exhausted"),
        "real_name": ((403, {"code": 30011, "message": "verify"}), "key_rejected"),
        "busy": ((503, {"code": 50505, "message": "overloaded"}), "provider_overloaded"),
    },
    "xai": {
        "wrong_key": (
            (400, {"code": "invalid argument", "error": "Incorrect API key provided"}),
            "request_refused",
        ),
        "slow_down": (_error(429, "slow_down"), "rate_limited"),
    },
    "gemini": {
        "blocked_prompt": (
            (200, {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}),
            "content_refused",
        ),
        "blocked_image": (
            (200, {"candidates": [{"finishReason": "IMAGE_SAFETY", "content": {}}]}),
            "content_refused",
        ),
        "only_text": (
            (
                200,
                {
                    "candidates": [
                        {"finishReason": "NO_IMAGE", "content": {"parts": [{"text": "嗯"}]}}
                    ]
                },
            ),
            "no_image",
        ),
        "quota": (_error(429, 429, status="RESOURCE_EXHAUSTED"), "rate_limited"),
        "no_model": (_error(404, 404, status="NOT_FOUND"), "model_unavailable"),
        "wrong_key": (
            _error(400, 400, "API key not valid. Please pass a valid API key."),
            "request_refused",
        ),
        "region": (
            _error(400, 400, "User location is not supported", status="FAILED_PRECONDITION"),
            "request_refused",
        ),
    },
}


@pytest.mark.parametrize("provider", list(ERRORS))
async def test_each_published_error_is_named_for_what_it_is(
    provider, database, tmp_path, monkeypatch
):
    current: list[Any] = []
    with OneApiVendor(
        {
            "/images/generations": lambda _body: current[-1],
            ":generateContent": lambda _body: current[-1],
        }
    ) as vendor:
        async with drawing_scene(
            database,
            tmp_path,
            monkeypatch,
            {"main": _profile(provider, vendor)},
            route=["main"] if provider in NAMED else None,
            started=False,
        ) as scene:
            read = {}
            for case, (answer, _) in ERRORS[provider].items():
                current.append(answer)
                result = await scene.draw({"prompt": PROMPT}, case)
                read[case] = {"error": result["error"], "message": result["message"]}
        asked = len(image_requests(vendor))
    path = RESULTS / "provider-errors.json"
    saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    saved[provider] = read
    save("provider-errors", saved)
    assert {case: item["error"] for case, item in read.items()} == {
        case: expected for case, (_, expected) in ERRORS[provider].items()
    }  # P4 + P5
    assert asked == len(read)  # no error was retried
