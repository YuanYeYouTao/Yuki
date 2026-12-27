"""One text request to the chosen model, independent of profile declarations."""

from dataclasses import dataclass

from yuki.domain.messages import ChatMessage, ChatRequest
from yuki.llm.base import LLMError
from yuki.model_runtime.models import ModelProfile
from yuki.model_runtime.pool import create_model_provider

FULL_OUTPUT_TOKENS = 32768


@dataclass(frozen=True, slots=True)
class ConnectionFacts:
    answered: bool = False
    total_tokens: int | None = None
    problem: LLMError | None = None

    def public(self) -> dict[str, object]:
        return {
            "answered": self.answered,
            "total_tokens": self.total_tokens,
            "error": type(self.problem).__name__ if self.problem is not None else None,
            "untested": ["tools", "image_input", "video_input", "embedding", "asr"],
        }


async def check_connection(profile: ModelProfile, api_key: str) -> ConnectionFacts:
    provider = create_model_provider(profile, api_key)
    try:
        response = await provider.complete(
            ChatRequest(
                messages=(ChatMessage(role="user", content="Reply OK."),),
                model=profile.model,
                max_output_tokens=profile.default_max_output_tokens,
                thinking_enabled=profile.thinking_enabled,
                reasoning_effort=profile.reasoning_effort,
            )
        )
    except LLMError as exc:
        return ConnectionFacts(problem=exc)
    finally:
        await provider.close()
    return ConnectionFacts(
        answered=bool(response.content.strip()), total_tokens=response.total_tokens
    )
