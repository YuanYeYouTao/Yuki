"""Re-use one paired root's previous message order, never its facts."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any

from yuki.domain.messages import ChatMessage
from yuki.model_runtime.capacity import message_token_cost


def _block(kind: str, **fields: Any) -> ChatMessage:
    return ChatMessage("user", _text({"kind": kind, **fields}))


# The freshest settled receipts are the likeliest to change again (a later
# settlement, a correction); they sit after the older ones and before the note.
HOLD = 2


def _text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _tokens(message: ChatMessage) -> int:
    return message_token_cost(message).items.tokens


@dataclass
class WakeLayout:
    previous: tuple[ChatMessage, ...]
    hint: dict[str, Any]
    material: ChatMessage | None = None
    fields: dict[str, Any] | None = None
    pending: set[str] | None = None

    @classmethod
    def resume(cls, previous: tuple[ChatMessage, ...], hint: dict[str, Any]) -> WakeLayout:
        # Exclude the old observations, dynamic state and protocol tail from
        # the comparison, even if their text happens to match new chat.
        size = hint.get("public_count", 0) + len(hint.get("positions", ()))
        return cls(previous[:size], hint)

    def split(
        self, host: tuple[ChatMessage, ...], public: tuple[ChatMessage, ...]
    ) -> tuple[tuple[ChatMessage, ...], tuple[int, ...] | None]:
        """Current facts, split by lifetime and placed after the old blocks
        ``select`` keeps.

        The rest follows: material, checkpoint, settled receipts newest first
        with the ``HOLD`` freshest last, then the note. Together the receipt
        blocks are exactly the current settled window. Also returns the number
        of public messages before each stable block when a kept block stays
        ahead of newer public messages.
        """
        assert self.fields is not None and self.pending is not None
        fields = self.fields.copy()
        window = fields.pop("execution_evidence")
        checkpoint = fields.pop("task_material")
        note = fields.pop("context_note")
        dynamic = {
            k: fields.pop(k)
            for k in (
                "unfinished_subtask_ids",
                "open_inputs",
                "open_inputs_instruction",
                "handover",
            )
            if k in fields
        }
        fields["instruction"] += (
            "笔记和摘要是当时的判断，以后续更正和实际回执为准。"
            "已结回执各带 created（发起时间）和 updated（最后更新时间），"
            "排列先后不表示时间；未决另列在现场。"
        )
        # The window is ordered by (updated, effect_key), newest first.
        settled = [row for row in window if row["effect_key"] not in self.pending]
        pending = [row for row in window if row["effect_key"] in self.pending]
        singles = {
            "work_current_material": fields,
            "work_checkpoint": {"kind": "work_checkpoint", "task_material": checkpoint},
            "work_judgment": {"kind": "work_judgment", "context_note": note},
        }
        blocks = self.select(public, singles, {row["effect_key"]: row for row in settled})
        kept = len(blocks)
        placed = {block["kind"] for block in blocks} | {
            row["effect_key"] for block in blocks for row in block.get("execution_evidence", ())
        }
        blocks.extend(
            singles[kind]
            for kind in ("work_current_material", "work_checkpoint")
            if kind not in placed
        )
        fresh = {row["effect_key"] for row in settled[:HOLD]}
        rest = [row for row in settled if row["effect_key"] not in placed]
        older = [row for row in rest if row["effect_key"] not in fresh]
        newest = [row for row in reversed(rest) if row["effect_key"] in fresh]
        blocks.extend(
            {"kind": "work_receipts", "execution_evidence": group}
            for group in (older, newest)
            if group
        )
        if "work_judgment" not in placed:
            blocks.append(singles["work_judgment"])
        end = len(public) - 1
        positions = [*self.hint.get("positions", [])[:kept], *[end] * (len(blocks) - kept)]
        self.hint = {"positions": positions, "public_count": end}
        stable = [ChatMessage("user", _text(block)) for block in blocks]
        stable[-1] = replace(stable[-1], cache_breakpoint=True)
        live = [m for m in host if m is not self.material]
        if pending or dynamic:
            live.append(_block("work_live", execution_evidence=pending, **dynamic))
        return (*stable, *live), (tuple(positions) if positions[0] < end else None)

    def select(
        self,
        public: tuple[ChatMessage, ...],
        singles: dict[str, dict[str, Any]],
        rows: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """The last request's stable blocks that keep their old place, or none.

        Walk the last request in its physical order: public messages by index,
        material, checkpoint and note by kind and full text, a receipt by its
        ``effect_key`` and then its full row (the row carries its stored
        ``updated`` version). Stop at the first difference. A receipts block
        cut short there still keeps its identical leading rows: the window
        drops the oldest rows from its end, a revision ends it early.

        Keep them only when they outweigh the public messages not matched yet.
        The shared candidate credits even unseen chat as reusable; the private
        path only exact matches in this root's last request. Public messages
        matched on both paths cancel out. Otherwise everything is laid out anew
        after the full public history.
        """
        positions = self.hint.get("positions", [])
        end = len(public) - 1
        blocks: list[dict[str, Any]] = []
        seen = 0
        for message in self.previous:
            if len(blocks) < len(positions) and positions[len(blocks)] == seen:
                old = json.loads(message.content or "")
                if old["kind"] != "work_receipts":
                    if _text(old) != _text(singles[old["kind"]]):
                        break
                    blocks.append(singles[old["kind"]])
                    continue
                kept = []
                for item in old["execution_evidence"]:
                    row = rows.get(item["effect_key"])
                    if row is None or _text(row) != _text(item):
                        break
                    kept.append(row)
                if kept:
                    blocks.append({"kind": "work_receipts", "execution_evidence": kept})
                if len(kept) < len(old["execution_evidence"]):
                    break
            elif seen == end or message != public[seen]:
                break
            else:
                seen += 1
        reusable = sum(_tokens(ChatMessage("user", _text(block))) for block in blocks)
        delta = sum(_tokens(m) for m in public[seen:-1])
        return blocks if reusable > delta else []
