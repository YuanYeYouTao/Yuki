"""Picture descriptions by the main model; a separate connection only helps one that is blind."""

from __future__ import annotations

import time

from yuki.domain.messages import ChatImage, ChatMessage, ChatRequest
from yuki.llm.base import LLMError
from yuki.model_runtime.executor import ModelExecutor
from yuki.model_runtime.models import ModelCapability, ModelExecutionPriority, ModelTask
from yuki.vision.base import VisionConfigurationError, VisionError, VisionProvider
from yuki.vision.models import PreparedVisualInput, VisionAnalysisOptions, VisualObservation
from yuki.vision.observation import (
    VISION_SYSTEM_PROMPT,
    observation_task,
    parse_observation,
    picture_label,
)


class MainModelVisionProvider:
    """The chat route's own request, key, accounting and fallbacks; chat turns go first.

    The route may change while Yuki runs, so who sees is decided per picture.
    """

    def __init__(self, models: ModelExecutor, separate: VisionProvider | None = None) -> None:
        self._models = models
        self._separate = separate

    @property
    def _sees(self) -> bool:
        return ModelCapability.IMAGE_INPUT in self._models.capabilities(ModelTask.CHAT_AGENT)

    @property
    def provider_name(self) -> str:
        if self._separate is not None and not self._sees:
            return self._separate.provider_name
        return "main_model"

    @property
    def model_name(self) -> str:
        if self._separate is not None and not self._sees:
            return self._separate.model_name
        return self._models.model_name(ModelTask.CHAT_AGENT)

    async def analyze(
        self,
        inputs: tuple[PreparedVisualInput, ...],
        question: str,
        *,
        options: VisionAnalysisOptions | None = None,
    ) -> VisualObservation:
        if not self._sees:
            if self._separate is not None:
                return await self._separate.analyze(inputs, question, options=options)
            raise VisionConfigurationError("not_configured", "主模型不支持图片输入")
        started = time.perf_counter()
        labels = [
            f"{picture_label(index, item)}：{len(item.frames)} 帧"
            for index, item in enumerate(inputs, start=1)
        ]
        task = observation_task(question, options or VisionAnalysisOptions())
        frames = tuple(ChatImage(frame.data_url) for item in inputs for frame in item.frames)
        try:
            response = await self._models.execute(
                ModelTask.CHAT_AGENT,
                ChatRequest(
                    messages=(
                        ChatMessage(role="system", content=VISION_SYSTEM_PROMPT),
                        ChatMessage(
                            role="user",
                            content="\n".join((*labels, task)),
                            images=frames,
                        ),
                    )
                ),
                priority=ModelExecutionPriority.BACKGROUND,
            )
        except LLMError as exc:
            raise VisionError("provider_failed", "主模型没有完成图片识别") from exc
        return parse_observation(
            response.content,
            inputs,
            provider="main_model",
            model=self._models.model_name(ModelTask.CHAT_AGENT),
            latency=time.perf_counter() - started,
        )

    async def close(self) -> None:
        # The model executor owns the main model's clients.
        if self._separate is not None:
            await self._separate.close()
