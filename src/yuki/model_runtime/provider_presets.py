"""Read-only connection presets shared by administration and deployment setup.

These are connection defaults, not model capabilities or routing decisions.
An existing connection keeps its explicit endpoint, protocol and credentials.
"""

from dataclasses import asdict, dataclass, replace
from typing import Any, Literal

from yuki.domain.audio import ASRProtocol
from yuki.llm.vendor_policy import RESPONSES_VENDORS
from yuki.model_runtime.models import CHATGPT_PLAN_BASE_URL
from yuki.model_runtime.profiles import _DEFAULT_REQUIREMENTS


@dataclass(frozen=True, slots=True)
class EmbeddingDefaults:
    provider: Literal["qwen_dashscope", "openai_compatible"]
    base_url: str
    # Setup tries this model with the chat key and connects it when a vector comes back.
    # Empty where the operator names the model: a local server, an Azure deployment.
    model: str = ""


@dataclass(frozen=True, slots=True)
class SpeechDefaults:
    """The vendor's transcription on the chat address; ``model`` empty: the chat model."""

    protocol: ASRProtocol
    model: str = ""


@dataclass(frozen=True, slots=True)
class ImageDefaults:
    """What this vendor's documented image API takes, beside its chat address.

    Only documented fields are sent. ``aspects`` are its square, portrait and landscape
    values; an empty ``formats`` means it has no field for the picture format.
    """

    # Drawn with when no route names one; empty: the operator names it (a deployment).
    model: str = ""
    # Replaces ``model`` when reference pictures are given.
    edit_model: str = ""
    adapter: Literal["images", "gemini"] = "images"
    path: str = "images/generations"
    edit_path: str = "images/edits"
    # How reference pictures are written: the name of the field and the shape of one item.
    references: Literal[
        "images.image_url", "images.url", "image", "input_references", "multipart"
    ] = "images.image_url"
    # 0: this vendor only draws from text.
    max_references: int = 16
    aspect_field: str = "size"
    aspects: tuple[str, str, str] = ("1024x1024", "1024x1536", "1536x1024")
    # Sent when no aspect was asked for; the vendor requires one.
    default_aspect: str = ""
    # The editing model refuses the aspect field.
    edit_aspect: bool = True
    formats: tuple[str, ...] = ()
    # Other documented fields, always sent with these values.
    fields: tuple[tuple[str, str], ...] = ()
    # Documented for ``model`` only; another model named by the operator may refuse them.
    model_fields: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ProviderPreset:
    provider: str
    display_name: str
    protocol: str
    default_base_url: str
    api_key_env_suggestion: str
    docs_url: str
    supports_model_listing: bool
    embedding_defaults: EmbeddingDefaults | None = None
    speech_defaults: SpeechDefaults | None = None
    image_defaults: ImageDefaults | None = None


_RATIOS = ("1:1", "2:3", "3:2")
_BASE64 = ("response_format", "b64_json")

# OpenAI's published credits per million input, cached input and output tokens (2026-12).
_CHATGPT_PLAN_RATES = {
    "gpt-6.3-astra": (200, 10, 1000),
    "gpt-6.2-sol": (50, 2.5, 250),
    "gpt-6.1-terra": (25, 1.25, 125),
    "gpt-6-luna": (2.5, 0.25, 12.5),
}


def chatgpt_plan_profiles() -> list[dict[str, Any]]:
    """Ready profiles for a ChatGPT plan account; the caller adds ``oauth_account``.

    Which of them an account may use is the account's own model list, not this table.
    """
    return [
        {
            "provider": "openai",
            "protocol": "responses",
            "base_url": CHATGPT_PLAN_BASE_URL,
            "model": model,
            "credit_rates": {"input": incoming, "cached_input": cached, "output": output},
            "timeout_seconds": 600.0,
            "max_retries": 2,
            "default_temperature": 0.7,
            "default_max_output_tokens": 32768,
            "reasoning_effort": "medium",
            "capabilities": [
                "tools",
                "structured_output",
                "reasoning",
                "image_input",
                "long_context",
            ],
        }
        for model, (incoming, cached, output) in _CHATGPT_PLAN_RATES.items()
    ]


_CHAT_PRESETS = (
    ProviderPreset(
        "openai",
        "OpenAI",
        "chat_completions",
        "https://api.openai.com/v1",
        "OPENAI_API_KEY",
        "https://developers.openai.com/api/reference/overview",
        True,
        EmbeddingDefaults(
            "openai_compatible", "https://api.openai.com/v1", "text-embedding-3-small"
        ),
        speech_defaults=SpeechDefaults("audio_transcriptions", "gpt-transcribe"),
        image_defaults=ImageDefaults(
            "gpt-image-2.6-flare",
            formats=("png", "jpeg", "webp"),
            fields=(("background", "opaque"),),
        ),
    ),
    ProviderPreset(
        "deepseek",
        "DeepSeek",
        "chat_completions",
        "https://api.deepseek.com/v1",
        "DEEPSEEK_API_KEY",
        "https://api-docs.deepseek.com/",
        True,
        speech_defaults=SpeechDefaults("deepseek"),
    ),
    ProviderPreset(
        "qwen",
        "Qwen / 阿里雲百鍊",
        "chat_completions",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "DASHSCOPE_API_KEY",
        "https://help.aliyun.com/zh/model-studio/getting-started/first-api-call-to-qwen",
        True,
        EmbeddingDefaults(
            "qwen_dashscope", "https://dashscope.aliyuncs.com/api/v1", "qwen3.7-text-embedding"
        ),
        speech_defaults=SpeechDefaults("chat_completions", "qwen3-asr-flash"),
        image_defaults=ImageDefaults(
            "qwen-image-3.0-pro",
            edit_path="images/generations",
            references="image",
            max_references=3,
            fields=(_BASE64,),
        ),
    ),
    ProviderPreset(
        "moonshot",
        "Moonshot / Kimi",
        "chat_completions",
        "https://api.moonshot.ai/v1",
        "MOONSHOT_API_KEY",
        "https://platform.moonshot.ai/docs/",
        True,
    ),
    ProviderPreset(
        "zhipu",
        "智譜 GLM",
        "chat_completions",
        "https://open.bigmodel.cn/api/paas/v4",
        "ZHIPU_API_KEY",
        "https://docs.bigmodel.cn/",
        False,
        embedding_defaults=EmbeddingDefaults(
            "openai_compatible", "https://open.bigmodel.cn/api/paas/v4", "embedding-3"
        ),
        speech_defaults=SpeechDefaults("audio_transcriptions", "glm-asr-2512"),
        image_defaults=ImageDefaults(
            "glm-image", max_references=0, aspects=("1280x1280", "1056x1568", "1568x1056")
        ),
    ),
    ProviderPreset(
        "doubao",
        "豆包 / 火山方舟",
        "chat_completions",
        "https://ark.cn-beijing.volces.com/api/v3",
        "ARK_API_KEY",
        "https://docs.volcengine.com/docs/ark/base-url-and-authentication",
        False,
        image_defaults=ImageDefaults(
            "doubao-seedream-5-5-261028",
            edit_path="images/generations",
            references="image",
            max_references=10,
            aspects=("2048x2048", "1664x2496", "2496x1664"),
            formats=("png", "jpeg"),
            fields=(_BASE64,),
            model_fields=(("background", "opaque"),),
        ),
    ),
    ProviderPreset(
        "minimax",
        "MiniMax",
        "chat_completions",
        "https://api.minimax.io/v1",
        "MINIMAX_API_KEY",
        "https://platform.minimax.io/docs/api-reference/text-openai-api",
        False,
        speech_defaults=SpeechDefaults("minimax", "asr-1.0"),
        image_defaults=ImageDefaults(
            "MiniMax-H3-Image",
            aspect_field="aspect_ratio",
            aspects=_RATIOS,
            formats=("png", "jpeg", "webp"),
            # The vendor draws in 4K unless told otherwise, at twice the price.
            fields=(_BASE64, ("area", "2K")),
        ),
    ),
    ProviderPreset(
        "openrouter",
        "OpenRouter",
        "chat_completions",
        "https://openrouter.ai/api/v1",
        "OPENROUTER_API_KEY",
        "https://openrouter.ai/docs/quickstart",
        True,
        embedding_defaults=EmbeddingDefaults(
            "openai_compatible", "https://openrouter.ai/api/v1", "openai/text-embedding-3-small"
        ),
        speech_defaults=SpeechDefaults("audio_transcriptions", "openai/whisper-large-v3"),
        image_defaults=ImageDefaults(
            "openai/gpt-image-2.6-flare",
            edit_path="images/generations",
            references="input_references",
            aspect_field="aspect_ratio",
            aspects=_RATIOS,
            formats=("png", "jpeg", "webp"),
            fields=(("background", "opaque"),),
        ),
    ),
    ProviderPreset(
        "siliconflow",
        "SiliconFlow / 矽基流動",
        "chat_completions",
        "https://api.siliconflow.cn/v1",
        "SILICONFLOW_API_KEY",
        "https://api-docs.siliconflow.cn/",
        True,
        EmbeddingDefaults(
            "openai_compatible", "https://api.siliconflow.cn/v1", "Qwen/Qwen3-Embedding-8B"
        ),
        speech_defaults=SpeechDefaults("audio_transcriptions", "FunAudioLLM/SenseVoiceSmall"),
        image_defaults=ImageDefaults(
            "Qwen/Qwen-Image",
            edit_model="Qwen/Qwen-Image-Edit-2509",
            edit_path="images/generations",
            references="images.url",
            max_references=3,
            aspect_field="image_size",
            aspects=("1328x1328", "1056x1584", "1584x1056"),
            default_aspect="1328x1328",
            edit_aspect=False,
        ),
    ),
    ProviderPreset(
        "together",
        "Together AI",
        "chat_completions",
        "https://api.together.xyz/v1",
        "TOGETHER_API_KEY",
        "https://docs.together.ai/docs/openai-api-compatibility",
        True,
        EmbeddingDefaults("openai_compatible", "https://api.together.xyz/v1"),
        speech_defaults=SpeechDefaults("audio_transcriptions", "openai/whisper-large-v3"),
    ),
    ProviderPreset(
        "groq",
        "Groq",
        "chat_completions",
        "https://api.groq.com/openai/v1",
        "GROQ_API_KEY",
        "https://console.groq.com/docs/overview",
        True,
        speech_defaults=SpeechDefaults("audio_transcriptions", "whisper-large-v3"),
    ),
    ProviderPreset(
        "mistral",
        "Mistral AI",
        "chat_completions",
        "https://api.mistral.ai/v1",
        "MISTRAL_API_KEY",
        "https://docs.mistral.ai/api/",
        True,
        EmbeddingDefaults("openai_compatible", "https://api.mistral.ai/v1", "mistral-embed"),
        speech_defaults=SpeechDefaults("audio_transcriptions", "voxtral-small-transcribe-3-1"),
    ),
    ProviderPreset(
        "xai",
        "xAI",
        "chat_completions",
        "https://api.x.ai/v1",
        "XAI_API_KEY",
        "https://docs.x.ai/docs/overview",
        True,
        speech_defaults=SpeechDefaults("xai", "grok-voice-transcribe-2.0"),
        image_defaults=ImageDefaults(
            "grok-imagine-image-2.0",
            references="images.url",
            max_references=5,
            aspect_field="aspect_ratio",
            aspects=_RATIOS,
            fields=(_BASE64,),
        ),
    ),
    ProviderPreset(
        "azure_openai",
        "Azure OpenAI",
        "chat_completions",
        "",
        "AZURE_OPENAI_API_KEY",
        "https://learn.microsoft.com/en-us/azure/ai-foundry/openai/api-version-lifecycle",
        True,
        EmbeddingDefaults("openai_compatible", ""),
        image_defaults=ImageDefaults(references="multipart", formats=("png", "jpeg")),
    ),
    ProviderPreset(
        "openai_compatible",
        "自訂（OpenAI 相容）",
        "chat_completions",
        "",
        "YUKI_MODEL_API_KEY",
        "https://developers.openai.com/api/reference/overview",
        True,
        EmbeddingDefaults("openai_compatible", "", "text-embedding-3-small"),
        speech_defaults=SpeechDefaults("audio_transcriptions", "gpt-transcribe"),
    ),
)

# GPT-6 refuses function tools together with reasoning on Chat Completions.
_RESPONSES_FIRST = frozenset({"openai", "azure_openai"})

PROVIDER_PRESETS = (
    *(
        replace(preset, protocol="responses") if preset.provider in _RESPONSES_FIRST else preset
        for preset in _CHAT_PRESETS
    ),
    *(
        replace(preset, display_name=f"{preset.display_name} · Chat Completions")
        if preset.provider in _RESPONSES_FIRST
        else replace(
            preset, protocol="responses", display_name=f"{preset.display_name} · Responses"
        )
        for preset in _CHAT_PRESETS
        if preset.provider in RESPONSES_VENDORS
    ),
    ProviderPreset(
        "anthropic",
        "Anthropic / Claude",
        "anthropic_messages",
        "https://api.anthropic.com/v1",
        "ANTHROPIC_API_KEY",
        "https://platform.claude.com/docs/en/api/overview",
        True,
    ),
    ProviderPreset(
        "gemini",
        "Google Gemini",
        "gemini",
        "https://generativelanguage.googleapis.com/v1beta",
        "GEMINI_API_KEY",
        "https://ai.google.dev/gemini-api/docs",
        True,
        EmbeddingDefaults(
            "openai_compatible",
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "gemini-embedding-2",
        ),
        SpeechDefaults("gemini"),
        ImageDefaults(
            "gemini-nano-banana-3",
            adapter="gemini",
            max_references=14,
            aspect_field="aspectRatio",
            aspects=_RATIOS,
            formats=("png", "jpeg"),
            model_fields=(("background", "OPAQUE"),),
        ),
    ),
    ProviderPreset(
        "anthropic",
        "自訂（Claude Messages）",
        "anthropic_messages",
        "",
        "YUKI_MODEL_API_KEY",
        "https://platform.claude.com/docs/en/api/overview",
        True,
    ),
    ProviderPreset(
        "gemini",
        "自訂（Gemini）",
        "gemini",
        "",
        "YUKI_MODEL_API_KEY",
        "https://ai.google.dev/gemini-api/docs",
        True,
        speech_defaults=SpeechDefaults("gemini"),
    ),
    ProviderPreset(
        "openai_compatible",
        "本機（Ollama）",
        "chat_completions",
        "http://localhost:11434/v1",
        "",
        "https://docs.ollama.com/api/openai-compatibility",
        True,
        EmbeddingDefaults("openai_compatible", "http://localhost:11434/v1"),
    ),
    ProviderPreset(
        "openai_compatible",
        "本機（LM Studio）",
        "chat_completions",
        "http://localhost:1234/v1",
        "",
        "https://lmstudio.ai/docs/developer/openai-compat",
        True,
        EmbeddingDefaults("openai_compatible", "http://localhost:1234/v1"),
    ),
)


def provider_presets() -> list[dict[str, Any]]:
    """Return public metadata without exposing mutable shared dictionaries."""
    result = []
    for preset in PROVIDER_PRESETS:
        item = asdict(preset)
        # The wire details stay here; a client shows whether this key also draws, and with what.
        images = item.pop("image_defaults")
        item["image_model"] = images["model"] if images is not None else None
        item["embedding_provider"] = (
            preset.embedding_defaults.provider if preset.embedding_defaults is not None else None
        )
        item["supports_embedding"] = preset.embedding_defaults is not None
        result.append(item)
    return result


def task_requirements() -> dict[str, list[str]]:
    return {
        **{
            task.value: sorted(capability.value for capability in required)
            for task, required in _DEFAULT_REQUIREMENTS.items()
        },
        "embedding": [],
        "vision": ["image_input"],
        "asr": [],
        "search": ["native_web_search"],
    }
