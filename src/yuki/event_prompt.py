"""Shared, lossless chat-event rendering for model conversation context.

One event's public text is a pure function of that event's own stored facts plus the
deployment's renderer settings (character display name, timezone). Turn-only
material (quoted bodies, attachment indexes, voice prompts) never enters it.
"""

from __future__ import annotations

import sys
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Set
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from yuki.domain.audio import transcript_context
from yuki.domain.messages import ChatMessage, sanitize_display_name, sanitize_input
from yuki.persistence.repository_records import EventRecord
from yuki.time.formatting import local_datetime, local_iso, stored_utc

_MAIN_HISTORY_GROUP_SPAN = timedelta(minutes=5)


def proactive_message_label(row: EventRecord) -> str | None:
    """Return a model-only label for one genuine Yuki proactive message."""

    if row.direction == "outbound" and row.origin == "proactive_private":
        return "[主动消息｜Yuki 主动发起]"
    if row.direction != "outbound" or row.origin != "plugin_background":
        return None
    if row.caused_by_event_id is None:
        return "[主动消息｜历史来源未知]"
    return f"[主动消息｜由外部事件 #{row.caused_by_event_id} 触发]"


def prompt_origin_class(row: EventRecord) -> str:
    """Return the stable history grouping class for one event."""

    if row.direction == "outbound" and row.origin == "plugin_background":
        return "plugin_proactive"
    return "ordinary"


class EventPromptIndex:
    """One source epoch's append-only reference metadata, owned by its projection."""

    def __init__(self, events: Iterable[EventRecord] = ()) -> None:
        self._rows: dict[int, tuple[int, EventRecord]] = {}
        self._ordered: list[EventRecord] = []
        self._sorted_ids: list[int] = []
        self._maximum_id = 0
        self._nested_bytes = 0
        self.extend({row.id: row for row in events}.values())

    @property
    def estimated_bytes(self) -> int:
        """Owned reference-index containers; source metadata rows are counted once by its owner."""
        return self._nested_bytes + sum(
            sys.getsizeof(value)
            for value in (
                self,
                self.__dict__,
                self._rows,
                self._ordered,
                self._sorted_ids,
            )
        )

    def extend(self, events: Iterable[EventRecord]) -> None:
        """Add new metadata. Normal warm callers append IDs above their captured H.

        Older missing dependencies belong in capture(extra_events=...), so they
        do not change already captured references on the warm path.
        """
        for row in sorted(events, key=lambda event: event.id):
            if row.id in self._rows:
                continue
            ordinal = len(self._ordered)
            entry = ordinal, row
            self._rows[row.id] = entry
            self._nested_bytes += sys.getsizeof(entry)
            self._ordered.append(row)
            self._sorted_ids.insert(bisect_right(self._sorted_ids, row.id), row.id)
            self._maximum_id = max(self._maximum_id, row.id)

    def capture(
        self,
        *,
        through_event_id: int | None = None,
        extra_events: Iterable[EventRecord] = (),
    ) -> EventPromptReferences:
        through = self._maximum_id if through_event_id is None else through_event_id
        base = EventPromptReferences(
            self,
            len(self._ordered),
            through,
            bisect_right(self._sorted_ids, through),
            None,
        )
        return base.with_events(extra_events)


@dataclass(frozen=True, slots=True)
class EventPromptReferences:
    """A fixed H/ordinal view; later owner appends cannot change its answers."""

    _index: EventPromptIndex
    _cutoff: int
    _through: int
    _base_count: int
    _extra: EventPromptIndex | None

    def get(self, event_id: int) -> EventRecord | None:
        if event_id > self._through:
            return None
        if self._extra is not None:
            extra = self._extra._rows.get(event_id)
            if extra is not None:
                return extra[1]
        found = self._index._rows.get(event_id)
        return found[1] if found is not None and found[0] < self._cutoff else None

    @property
    def event_ids(self) -> Set[int]:
        return _ReferenceIds(self)

    def with_events(self, events: Iterable[EventRecord]) -> EventPromptReferences:
        additions = tuple(events)
        if not additions:
            return self
        previous = self._extra._ordered if self._extra is not None else ()
        overlay = EventPromptIndex((*previous, *additions))
        return EventPromptReferences(
            self._index,
            self._cutoff,
            self._through,
            self._base_count,
            overlay,
        )

    def iter_events(self) -> Iterator[EventRecord]:
        """Iterate only this capture's metadata; never iterate a live owner dict."""
        for ordinal in range(self._cutoff):
            original = self._index._ordered[ordinal]
            row = self.get(original.id)
            if row is not None:
                yield row
        if self._extra is not None:
            for row in self._extra._ordered:
                base = self._index._rows.get(row.id)
                if row.id <= self._through and (base is None or base[0] >= self._cutoff):
                    yield row


@dataclass(frozen=True, slots=True, eq=False)
class _ReferenceIds(Set[int]):
    references: EventPromptReferences

    def __contains__(self, value: object) -> bool:
        return isinstance(value, int) and self.references.get(value) is not None

    def __iter__(self) -> Iterator[int]:
        return (row.id for row in self.references.iter_events())

    def __len__(self) -> int:
        refs = self.references
        extra = 0
        if refs._extra is not None:
            for row in refs._extra._ordered:
                base = refs._index._rows.get(row.id)
                if row.id <= refs._through and (base is None or base[0] >= refs._cutoff):
                    extra += 1
        return refs._base_count + extra

    @classmethod
    def _from_iterable[T](cls, values: Iterable[T]) -> Set[T]:
        return frozenset(values)


def self_mention_content(row: EventRecord, content: str, self_name: str) -> str:
    """Return ``content`` with Yuki's native mention spans under her character name."""

    # Native spans index the stored body, so only that exact text is rewritten.
    if content != row.content:
        return content
    parts: list[str] = []
    cursor = 0
    for segment in row.segments:
        data = segment.get("data")
        if segment.get("type") != "mention" or not isinstance(data, dict):
            continue
        if data.get("kind") != "yuki" or "text_start" not in data:
            continue
        start, end = int(data["text_start"]), int(data["text_end"])
        parts.extend((content[cursor:start], f"@{self_name}"))
        cursor = end
    return "".join(parts) + content[cursor:] if parts else content


def self_mention_evidence(row: EventRecord, self_name: str) -> str:
    """Return the event's evidence text as models read it, Yuki's own mentions renamed."""

    shown = self_mention_content(row, row.content, self_name)
    return shown + row.evidence_content[len(row.content) :]


class ChatEventPromptRenderer:
    """Render one canonical prompt envelope for the main Agent."""

    def __init__(self, *, self_name: str, timezone: str = "Asia/Shanghai") -> None:
        self._self_name = sanitize_display_name(self_name)
        self._timezone = timezone

    def message(self, row: EventRecord) -> ChatMessage:
        """Return the provider-neutral message produced by the shared event projection."""

        return ChatMessage(
            role="assistant" if row.direction == "outbound" else "user",
            content=self.render_event(row),
        )

    def reference_message(self, row: EventRecord) -> ChatMessage:
        """Return the compact stable-event projection used by conversational models."""

        rendered = self.render_reference_event(row)
        if row.event_kind == "message" and rendered:
            header, separator, event_line = rendered.partition("\n")
            if separator:
                local_time = local_datetime(row.occurred_at, self._timezone).strftime("%H:%M:%S")
                rendered = f"[{local_time}｜{header[1:]}\n{event_line}"
        return ChatMessage(
            role="assistant" if row.direction == "outbound" else "user",
            content=rendered,
        )

    def main_agent_history(
        self,
        rows: Iterable[EventRecord],
    ) -> tuple[tuple[int, tuple[int, ...], ChatMessage], ...]:
        """Group adjacent visible events from one immutable sender identity."""
        return self.main_agent_history_views(rows)[0]

    def main_agent_history_views(
        self, rows: Iterable[EventRecord]
    ) -> tuple[
        tuple[tuple[int, tuple[int, ...], ChatMessage], ...],
        tuple[tuple[int, tuple[int, ...], ChatMessage], ...],
    ]:
        """Render once, retaining individual views of the same events."""

        grouped: list[tuple[int, tuple[int, ...], ChatMessage]] = []
        individual: list[tuple[int, tuple[int, ...], ChatMessage]] = []
        group_ids: list[int] = []
        group_lines: list[str] = []
        first_message: ChatMessage | None = None
        previous_key: tuple[str, tuple[str, ...], str, str, int | None] | None = None
        group_start_utc: datetime | None = None
        group_last_utc: datetime | None = None
        group_local_day: date | None = None

        def finish_group() -> None:
            if first_message is not None:
                grouped.append(
                    (
                        group_ids[0],
                        tuple(group_ids),
                        first_message
                        if len(group_ids) == 1
                        else ChatMessage(first_message.role, "\n".join(group_lines)),
                    )
                )

        for row in rows:
            if row.event_kind == "external_event":
                continue
            message = self.reference_message(row)
            rendered = (message.content or "").strip()
            if not rendered:
                continue
            individual.append((row.id, (row.id,), message))
            group_key = self.group_identity(row)
            occurred_utc = stored_utc(row.occurred_at)
            local_day = local_datetime(row.occurred_at, self._timezone).date()
            within_group_span = (
                group_start_utc is not None
                and group_last_utc is not None
                and group_last_utc <= occurred_utc
                and group_start_utc <= occurred_utc <= group_start_utc + _MAIN_HISTORY_GROUP_SPAN
                and group_local_day == local_day
            )
            if group_ids and previous_key == group_key and within_group_span:
                _, separator, event_line = rendered.partition("\n")
                if separator:
                    group_ids.append(row.id)
                    group_lines.append(event_line)
                    group_last_utc = occurred_utc
                    continue
            finish_group()
            group_ids = [row.id]
            group_lines = [message.content or ""]
            first_message = message
            previous_key = group_key
            group_start_utc = occurred_utc
            group_last_utc = occurred_utc
            group_local_day = local_day
        finish_group()
        return tuple(grouped), tuple(individual)

    def group_identity(self, row: EventRecord) -> tuple[str, tuple[str, ...], str, str, int | None]:
        """The exact metadata key shared with the owner's raw grouping index."""
        return (
            "assistant" if row.direction == "outbound" else "user",
            self._sender_identity(row),
            row.sender_display_name,
            prompt_origin_class(row),
            row.caused_by_event_id,
        )

    def render_event(self, row: EventRecord) -> str:
        """Render content plus immutable sender, reply, and mention relationships."""

        content = self.event_content(self._with_self_mentions(row))
        if not content:
            return ""
        if row.event_kind == "external_event":
            return (
                "[外部会话事件；不是任何聊天成员的发言]\n"
                f"source={row.external_source or 'external'}; "
                f"type={row.external_event_type or 'event'}; "
                f"occurred_at={local_iso(row.occurred_at, self._timezone)}\n{content}"
            )
        return f"{self._event_envelope(row)} {content}"

    def render_reference_event(self, row: EventRecord) -> str:
        """Render one main-Agent event with a stable local event reference."""

        content = self.event_content(self._with_self_mentions(row))
        if not content:
            return ""
        if row.event_kind == "external_event":
            return self.render_event(row)
        fields = [f"#{row.id}"]
        reply = self._reply_field(row)
        if reply:
            fields.append(reply)
        mention_field = self._mention_field(row)
        if mention_field:
            fields.append(mention_field)
        if row.caused_by_relay:
            fields.append(f"转达:#{row.caused_by_event_id}")
        envelope = proactive_message_label(row) or (
            f"[{self._display_name(row)}|{self._principal_ref(row)}]"
        )
        return f"{envelope}\n{'|'.join(fields)}>{content}"

    @staticmethod
    def event_content(row: EventRecord) -> str:
        """Return clean visible event content without internal transport markers."""

        forwarded = any(
            isinstance(segment, dict) and segment.get("type") == "forward"
            for segment in row.segments
        )

        def marked(content: str) -> str:
            marker = "[含合併轉發]"
            return (
                f"{content}\n{marker}".strip() if forwarded and marker not in content else content
            )

        segment_types = {
            str(segment.get("type", "")) for segment in row.segments if isinstance(segment, dict)
        }
        if row.direction == "outbound" and "image" in segment_types:
            parts = []
            for segment in row.segments:
                data = segment.get("data")
                if not isinstance(data, dict):
                    continue
                if segment.get("type") == "text":
                    parts.append(str(data.get("text", "")))
                elif segment.get("type") == "image" and data.get("is_sticker"):
                    tags = data.get("tags")
                    if isinstance(tags, list):
                        label = "、".join(tag for tag in tags if isinstance(tag, str))
                        parts.append(f"[表情: {label}]" if label else "[表情]")
            return marked(sanitize_input("\n".join(parts)))
        # Not every ingress normalizes its stored body; the shown text does.
        base = sanitize_input(row.content)
        if row.audio_transcript:
            base = f"{base}\n{transcript_context(row.audio_transcript)}".strip()
        if not row.visual_summary:
            return marked(base)
        summary = f"[历史图片识别摘要]\n{row.visual_summary}"
        return marked(f"{base}\n{summary}".strip())

    def _event_envelope(self, row: EventRecord) -> str:
        fields = [
            f"发送者:{self._display_name(row)}",
            self._principal_ref(row),
            f"事件:#{row.id}",
        ]
        reply = self._reply_field(row)
        if reply:
            fields.append(reply)
        mention_field = self._mention_field(row)
        if mention_field:
            fields.append(mention_field)
        return f"[{'|'.join(fields)}]"

    @staticmethod
    def _reply_field(row: EventRecord) -> str:
        # Only the event's own facts: the target's internal ID, or that the quoted
        # message never reached the ledger. read_chat reads either on demand.
        if row.reply_to_event_id is not None:
            return f"回复:#{row.reply_to_event_id}"
        return "回复:账本外消息" if row.reply_to_message_id else ""

    def _mention_field(self, row: EventRecord) -> str:
        snapshots = tuple(
            data
            for segment in row.segments
            if segment.get("type") == "mention" and isinstance(data := segment.get("data"), dict)
        )
        labels = []
        for data in snapshots:
            if data.get("kind") == "yuki":
                shown = sanitize_display_name(str(data.get("display_name") or ""))
                name = (
                    f"{self._self_name}(显示为{shown})"
                    if shown and shown != self._self_name
                    else self._self_name
                )
            else:
                name = sanitize_display_name(
                    str(
                        data.get("display_name")
                        or ("全体成员" if data.get("kind") == "all" else "未识别成员")
                    )
                )
            account = data.get("account_id")
            labels.append(f"{name}/@{{account:{account}}}" if account else name)
        return f"提及:{','.join(labels)}" if labels else ""

    @staticmethod
    def _principal_ref(row: EventRecord) -> str:
        if row.author_person_id:
            return f"person:{row.author_person_id}"
        if row.author_presence_id:
            return f"presence:{row.author_presence_id}"
        if row.author_account_id:
            return f"account:{row.author_account_id}"
        return row.author_kind or "unknown"

    def _sender_identity(self, row: EventRecord) -> tuple[str, ...]:
        if row.author_person_id or row.author_presence_id or row.author_account_id:
            return (self._principal_ref(row),)
        return (row.author_kind or "unknown", row.platform, row.sender_user_id)

    def _display_name(self, row: EventRecord) -> str:
        # Yuki's lines read under the current character name; an event-time card or the
        # transport fallback would hide from her that these lines are her own.
        return self._self_name if row.author_kind == "yuki" else row.sender_display_name

    def _with_self_mentions(self, row: EventRecord) -> EventRecord:
        content = self_mention_content(row, row.content, self._self_name)
        return row if content == row.content else replace(row, content=content)
