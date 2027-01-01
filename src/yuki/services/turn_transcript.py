"""Ordered, turn-local request journal shared by all Agent entrypoints.

Provider continuations are opaque checkpoints. Only the latest checkpoint is
serialized; the entries after it are an ordered delta, never regrouped by role.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, cast
from uuid import uuid4

from yuki.capabilities.media import result_images
from yuki.domain.messages import (
    ChatMessage,
    ChatRequest,
    FunctionCallOutput,
    ProviderContinuation,
    ToolCall,
    ToolFunction,
    prompt_json,
)
from yuki.llm.base import LLMInvalidRequestError
from yuki.llm.request_media import (
    MediaReplay,
    is_tool_media_observation,
    replay_slots,
    tool_media_observation,
)


class DispatchOrigin(StrEnum):
    """Authority of the transcript selected for this model dispatch."""

    COMPOSED_INITIAL = "composed_initial"
    WORK_RECOVERY = "work_recovery"


@dataclass(frozen=True, slots=True)
class TranscriptRequest:
    messages: tuple[ChatMessage, ...]
    continuation: ProviderContinuation | None
    items: tuple[ChatMessage | FunctionCallOutput, ...]
    origin: DispatchOrigin = DispatchOrigin.COMPOSED_INITIAL
    layout_public_initial: tuple[ChatMessage, ...] | None = None
    layout_host_initial: tuple[ChatMessage, ...] = ()
    layout_current_inputs: tuple[ChatMessage, ...] = ()
    layout_fork: tuple[int, ...] | None = None

    def matches_public(self, public: tuple[ChatMessage, ...], *, with_trigger: bool) -> bool:
        """Check the admitted logical composition and its exact Host splice."""
        source = self.layout_public_initial
        if source is None:
            return self.messages[: len(public)] == public
        if (source if with_trigger else source[:-1]) != public:
            return False
        expected = initial_order(
            source, self.layout_host_initial, self.layout_current_inputs, self.layout_fork
        )
        return self.messages[: len(expected)] == expected


def initial_order(
    public: tuple[ChatMessage, ...],
    host: tuple[ChatMessage, ...],
    inputs: tuple[ChatMessage, ...],
    fork: tuple[int, ...] | None,
) -> tuple[ChatMessage, ...]:
    if fork is None:
        return (*public[:-1], *host, public[-1], *inputs)
    # Each position is the number of logical public items before one stable
    # Host block. Only the private rendering keeps the earlier public marker.
    history = list(public[:-1])
    for i in range(len(history) - 1, -1, -1):
        if history[i].cache_breakpoint:
            history[i] = replace(history[i], cache_breakpoint=False)
        if i < fork[0] and history[i].role == "user":
            history[i] = replace(history[i], cache_breakpoint=True)
            break
    ordered: list[ChatMessage] = []
    cursor = 0
    for i, position in enumerate(fork):
        ordered.extend(history[cursor:position])
        ordered.append(host[i])
        cursor = position
    return (*ordered, *history[cursor:], *host[len(fork) :], public[-1], *inputs)


_DISPATCH_REQUEST: ContextVar[TranscriptRequest | None] = ContextVar(
    "main_agent_dispatch_request", default=None
)


def dispatch_request() -> TranscriptRequest | None:
    """The exact ordered input currently undergoing post-admission validation."""
    return _DISPATCH_REQUEST.get()


def recorded_response(value: dict[str, Any]) -> ChatMessage:
    """Read portable call facts from the existing model observation journal."""
    return ChatMessage(
        "assistant",
        value.get("content") or None,
        tool_calls=tuple(
            ToolCall(
                id=call["id"],
                function=ToolFunction(**call["function"]),
                type=call.get("type", "function"),
            )
            for call in value.get("tool_calls", [])
        ),
    )


def tool_result_evidence(
    assistant: ChatMessage | None,
    results: dict[str, str],
    *,
    call_key: Callable[[str], str | None] | None = None,
) -> ChatMessage:
    """Original results on a fresh chain, without transplanted native protocol."""
    return ChatMessage(
        "user",
        prompt_json(
            {
                "kind": "work_unobserved_tool_round",
                "content": assistant.content if assistant else None,
                "calls": [
                    {
                        "call_id": call.id,
                        **(
                            {"effect_key": key}
                            if call_key is not None and (key := call_key(call.id)) is not None
                            else {}
                        ),
                        "tool": call.function.name,
                        "arguments": call.function.arguments,
                        "result": results[call.id],
                    }
                    for call in assistant.tool_calls
                ]
                if assistant
                else [
                    {"call_id": identity, "result": result} for identity, result in results.items()
                ],
                "instruction": (
                    "These are original recorded tool results awaiting observation. "
                    "Continue from these results; do not replay the original calls."
                ),
            },
            separators=None,
        ),
    )


@contextmanager
def validating_request(request: TranscriptRequest) -> Iterator[None]:
    token = _DISPATCH_REQUEST.set(request)
    try:
        yield
    finally:
        _DISPATCH_REQUEST.reset(token)


class TurnTranscript:
    def __init__(self, messages: tuple[ChatMessage, ...]) -> None:
        self.chain_id = uuid4().hex
        self._layout_fork: tuple[int, ...] | None = None
        self._layout_public_initial: tuple[ChatMessage, ...] | None = None
        self._layout_host_initial: tuple[ChatMessage, ...] = ()
        self._layout_current_inputs: tuple[ChatMessage, ...] = ()
        self._entries: list[ChatMessage | FunctionCallOutput | ProviderContinuation] = list(
            messages
        )
        # Only accept appends checkpoints. Keep offsets, never a second copy of
        # provider state, so each result can find its representation in O(1).
        self._checkpoints: list[int] = []
        # Native checkpoints carry pixels but no Host provenance. Index their
        # original entries by wire position; only the uncoalesced tail grows.
        self._media_positions: dict[int, int] = {}
        # Resumed Host media may precede the first paid response. These
        # messages are inputs, never part of its tool-result pairing.
        self._initial_end = len(messages)
        # The provider continuation starts *after* messages. Its private
        # checkpoint must keep that paid prefix too, including any text-only
        # replacements. Reference the immutable request, never edit entries.
        self._sent_prefix: tuple[ChatMessage, ...] = ()

    def finalize_initial(
        self,
        public: tuple[ChatMessage, ...],
        host: tuple[ChatMessage, ...],
        current_inputs: tuple[ChatMessage, ...],
        *,
        fork: tuple[int, ...] | None = None,
    ) -> None:
        if self.continuation is not None or self._layout_public_initial is not None:
            raise ValueError("initial_layout_already_frozen")
        self._layout_public_initial = public
        self._layout_host_initial = host
        self._layout_current_inputs = current_inputs
        self._layout_fork = fork
        self._entries[:] = initial_order(public, host, current_inputs, fork)
        self._initial_end = len(self._entries)

    @property
    def continuation(self) -> ProviderContinuation | None:
        if not self._checkpoints:
            return None
        return cast(ProviderContinuation, self._entries[self._checkpoints[-1]])

    def append(self, message: ChatMessage) -> None:
        self._entries.append(message)

    def entries(self) -> tuple[ChatMessage | FunctionCallOutput | ProviderContinuation, ...]:
        """The original ordered entries, including their owned checkpoints."""
        return tuple(self._entries)

    def prefix(self, boundary: int) -> TurnTranscript:
        """Select an existing input prefix without editing provider state."""
        result = TurnTranscript(())
        result.chain_id = self.chain_id
        result._entries = deepcopy(self._entries[:boundary])
        result._checkpoints = self._checkpoints[
            : bisect_left(self._checkpoints, len(result._entries))
        ]
        result._media_positions = {
            wire: entry
            for wire, entry in self._media_positions.items()
            if entry < len(result._entries)
        }
        result._initial_end = min(self._initial_end, len(result._entries))
        result._layout_fork = self._layout_fork
        result._layout_public_initial = self._layout_public_initial
        result._layout_host_initial = self._layout_host_initial
        result._layout_current_inputs = self._layout_current_inputs
        return result

    def portable_entries(self) -> tuple[ChatMessage | FunctionCallOutput, ...]:
        """Public input/output records; opaque provider state is never summary text."""
        return tuple(
            item for item in self._entries if isinstance(item, (ChatMessage, FunctionCallOutput))
        )

    def checkpoint_images(self) -> Iterator[ChatMessage]:
        """The same selected inputs, native slots and unpaid tail on warm and cold rebase."""
        request = self.request(checkpoint=True)
        yield from (message for message in request.messages if message.images)
        if request.continuation is not None and self._media_positions:
            for wire, _ in replay_slots(request.continuation):
                if wire in self._media_positions:
                    yield cast(ChatMessage, self._entries[self._media_positions[wire]])
        yield from (item for item in request.items if isinstance(item, ChatMessage) and item.images)

    @property
    def replay_media(self) -> MediaReplay:
        return MediaReplay(
            self._media_positions,
            self._checkpoints[-1] + 1 if self._checkpoints else 0,
            lambda entry: cast(ChatMessage, self._entries[entry]),
        )

    def accept(
        self,
        continuation: ProviderContinuation | None,
        *,
        sent_request: ChatRequest | None = None,
        restored: dict[int, ChatMessage] | None = None,
    ) -> None:
        if sent_request is not None:
            self._sent_prefix = sent_request.messages
        if continuation is None:
            return
        previous = self.continuation
        if previous is not None and (previous.protocol, previous.profile_id) != (
            continuation.protocol,
            continuation.profile_id,
        ):
            raise LLMInvalidRequestError("continuation contract changed within a turn")
        if previous is None:
            self._initial_end = len(self._entries)
        if restored:
            for index, message in restored.items():
                self._media_positions[index] = len(self._entries)
                self._entries.append(message)
        if previous is not None and isinstance(previous.payload, tuple):
            offset = self._checkpoints[-1] + 1
            delta = (
                sent_request.continuation_items
                if sent_request is not None
                else self._entries[offset:]
            )
            sources = [
                i
                for i, item in enumerate(delta, offset)
                if isinstance(item, ChatMessage) and item.images
            ]
            if sources:
                positions = (i for i, _ in replay_slots(continuation, len(previous.payload)))
                self._media_positions.update(zip(positions, sources, strict=True))
        self._entries.append(deepcopy(continuation))
        self._checkpoints.append(len(self._entries) - 1)

    def append_result(self, call_id: str, result: str) -> None:
        if self.continuation is None:
            self.append(ChatMessage(role="tool", content=str(result), tool_call_id=call_id))
        else:
            self._entries.append(FunctionCallOutput(call_id=call_id, output=str(result)))

    def append_tool_media(self, results: Sequence[tuple[str, str]]) -> None:
        """After *all* paired receipts, append Host observations in call order.

        The user role transports pixels on existing protocols; it does not mint
        an inbound event, principal or new authorization. A call observed once
        (e.g. a recovered paired round) is not observed again; a later call that
        re-reads the same pixels is a new observation.
        """

        observed: set[ChatMessage] | None = None
        seen: set[str] = set()
        for call_id, result in results:
            images = result_images(result)
            if not images or call_id in seen:
                continue
            seen.add(call_id)
            if observed is None:
                observed = set()
                for index in range(len(self._entries) - 1, self._initial_end - 1, -1):
                    entry = self._entries[index]
                    if isinstance(entry, ProviderContinuation) or (
                        isinstance(entry, ChatMessage) and entry.role == "assistant"
                    ):
                        break
                    if isinstance(entry, ChatMessage) and is_tool_media_observation(entry):
                        observed.add(entry)
            # The complete receipt owns its call ID. The display separator
            # is also a legal character in an ID, so never parse it back.
            observation = tool_media_observation(call_id, images)
            if observed and (
                observation in observed
                or tool_media_observation(call_id, images, prior_format=True) in observed
            ):
                continue
            self.append(observation)

    def request(self, *, checkpoint: bool = False) -> TranscriptRequest:
        checkpoints = self._checkpoints
        prefix = self._sent_prefix if checkpoint else ()
        end = self._initial_end if checkpoints else len(self._entries)
        return TranscriptRequest(
            messages=prefix
            + tuple(
                item for item in self._entries[len(prefix) : end] if isinstance(item, ChatMessage)
            ),
            layout_public_initial=self._layout_public_initial,
            layout_fork=self._layout_fork,
            layout_host_initial=self._layout_host_initial,
            layout_current_inputs=self._layout_current_inputs,
            continuation=self.continuation,
            items=tuple(
                item
                for item in self._entries[checkpoints[-1] + 1 :]
                if isinstance(item, (ChatMessage, FunctionCallOutput))
            )
            if checkpoints
            else (),
        )
