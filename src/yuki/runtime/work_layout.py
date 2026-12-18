"""Re-use one paired root's previous message order, never its facts."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any

from yuki.domain.messages import ChatMessage
from yuki.model_runtime.capacity import message_token_cost


def _block(kind: str, **fields: Any) -> ChatMessage:
    return ChatMessage(
        "user", json.dumps({"kind": kind, **fields}, ensure_ascii=False, separators=(",", ":"))
    )


# The freshest settled receipts are the likeliest to change again (a later
# settlement, a correction); they sit after the older ones and before the note.
HOLD = 2


def _text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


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

    def _previous_blocks(self) -> list[dict[str, Any]]:
        """The last request's stable private blocks in order; only for comparison."""
        positions = self.hint.get("positions", [])
        blocks: list[dict[str, Any]] = []
        seen = 0
        for message in self.previous:
            if len(blocks) < len(positions) and positions[len(blocks)] == seen:
                blocks.append(json.loads(message.content or ""))
            else:
                seen += 1
        return blocks

    def split(self, host: tuple[ChatMessage, ...]) -> tuple[tuple[ChatMessage, ...], int]:
        """Current facts, split by lifetime and placed after the last request's
        longest still-identical prefix.

        Public items are matched by position in ``select``; here material,
        checkpoint and note match by kind, a receipt by its ``effect_key`` and
        then its full row (the row carries its stored ``updated`` version).
        The rest follows: material, checkpoint, settled receipts newest first
        with the ``HOLD`` freshest last, then the note. Together the receipt
        blocks are exactly the current settled window.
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
        rows = {row["effect_key"]: row for row in settled}
        blocks: list[dict[str, Any]] = []
        placed: set[str] = set()
        for old in self._previous_blocks():
            if old["kind"] != "work_receipts":
                if _text(old) != _text(singles[old["kind"]]):
                    break
                blocks.append(singles[old["kind"]])
                placed.add(old["kind"])
                continue
            kept = []
            for item in old["execution_evidence"]:
                row = rows.get(item["effect_key"])
                if row is None or _text(row) != _text(item):
                    break
                kept.append(row)
            if kept:
                blocks.append({"kind": "work_receipts", "execution_evidence": kept})
                placed.update(row["effect_key"] for row in kept)
            if len(kept) < len(old["execution_evidence"]):
                break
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
        # The hint holds only the old positions until select records the new ones.
        self.hint = {"positions": self.hint.get("positions", [])}
        stable = [ChatMessage("user", _text(block)) for block in blocks]
        stable[-1] = replace(stable[-1], cache_breakpoint=True)
        live = [m for m in host if m is not self.material]
        if pending or dynamic:
            live.append(_block("work_live", execution_evidence=pending, **dynamic))
        return (*stable, *live), len(stable)

    def select(
        self, public: tuple[ChatMessage, ...], stable: tuple[ChatMessage, ...]
    ) -> tuple[int, ...] | None:
        """Preserve a matching interleaving; append new receipts after new chat.

        For the shared candidate, credit even unseen chat as reusable. On the
        private path only credit exact matches in this root's last request.
        Public messages already matched on both paths cancel out.
        """
        end = len(public) - 1
        old_positions = self.hint["positions"]
        self.hint["public_count"] = end
        positions = [end] * len(stable)
        self.hint["positions"] = positions
        if not old_positions or old_positions[0] >= end:
            return None

        # Compare two ordered streams with the old physical path. This also
        # counts unchanged chat after the last previously stable receipt.
        seen = kept = 0
        for message in self.previous:
            if kept < len(old_positions) and old_positions[kept] == seen:
                if kept == len(stable) or message != stable[kept]:
                    break
                kept += 1
            elif seen == end or message != public[seen]:
                break
            else:
                seen += 1
        if not kept:
            return None
        reusable = sum(message_token_cost(m).items.tokens for m in stable[:kept])
        delta = sum(message_token_cost(m).items.tokens for m in public[seen:-1])
        if reusable <= delta:
            return None
        positions[:kept] = old_positions[:kept]
        return tuple(positions)
