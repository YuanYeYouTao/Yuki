"""Offline synthetic transcript microbenchmark. See media.md."""

import json
import statistics
import timeit

from yuki.capabilities.media import MediaResultText
from yuki.domain.messages import ChatImage, ChatMessage, ToolCall, ToolFunction
from yuki.llm.request_media import is_tool_media_observation, tool_media_observation
from yuki.services.turn_transcript import TurnTranscript


def image(i):
    return ChatImage(
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAw"
        "CAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
        source="history",
        source_event_id=i + 1,
        attachment_index=0,
    )


def count(t):
    return sum(isinstance(m, ChatMessage) and is_tool_media_observation(m) for m in t.entries())


def call(t, key):
    t.append(ChatMessage("assistant", tool_calls=(ToolCall(key, ToolFunction("view_file", "{}")),)))
    t.append_result(key, "{}")
    t.append_tool_media(((key, MediaResultText("{}", (image(0),))),))


def replay():
    t = TurnTranscript(())
    call(t, "same")
    n = [count(t)]
    t.append_tool_media((("same", MediaResultText("{}", (image(0),))),))
    n.append(count(t))
    call(t, "same")
    n.append(count(t))
    call(t, "different")
    n.append(count(t))
    assert n == [1, 1, 2, 3]
    return n


def case(h, n):
    prefix = tuple(tool_media_observation("previous" + str(i), (image(i),)) for i in range(h))
    batch = tuple((f"next{i}", MediaResultText("{}", (image(h + i),))) for i in range(n))

    def run():
        t = TurnTranscript(prefix)
        t.append_tool_media(batch)
        return t

    assert count(run()) == h + n
    return dict(
        history=h,
        batch=n,
        us=round(1e6 * statistics.median(timeit.repeat(run, number=7, repeat=5)) / 7, 2),
    )


if __name__ == "__main__":
    print(
        json.dumps(
            dict(
                results=[case(h, n) for h in (0, 64, 512, 2048) for n in (1, 8, 16)],
                counts_with_same_then_fresh_id=replay(),
            ),
            indent=2,
        )
    )
