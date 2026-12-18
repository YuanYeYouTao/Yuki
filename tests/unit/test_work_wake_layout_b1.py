"""B1 wake layout: rolling wakes of one root through split -> select -> initial_order.

Failure cases, written before the checks below:

* L1  The work_receipts blocks together are not exactly the current settled window:
      an item missing, an extra item, the same effect_key twice, or a pending item.
* L2  A revised receipt (same effect_key, new updated and text) keeps its old text,
      or the old version is reused as a prefix.
* L3  Equal text is deleted: two public messages or two receipts with the same body.
* L4  A changed or revoked note still shows its old text anywhere in the request.
* L5  After the material or the checkpoint changes, later old blocks are still kept
      in their old order (prefix reuse past the first difference).
* L6  Without a reusable prefix the two freshest settled receipts are not last among
      the receipts (oldest of the two first), or the rest is not newest first.
* L7  Unchanged facts plus a new receipt do not keep the previous stable blocks as a
      byte-identical prefix of the new request.
* L8  The layout hint keeps facts or grows past the stable block count.
* L9  The clock, live state or trigger moves before the stable blocks.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from yuki.domain.messages import ChatMessage
from yuki.runtime.work_layout import HOLD, WakeLayout
from yuki.services.turn_transcript import initial_order

SYSTEM = ChatMessage("system", "S")
INSTRUCTION = "continue"


def row(key: str, minute: int, text: str = "ok", *, created: int | None = None) -> dict[str, Any]:
    return {
        "tool": "run_command",
        "ok": True,
        "result": {"summary": text},
        "effect_key": key,
        "work_id": "W",
        "created": f"2026-12-17T10:{created if created is not None else minute:02d}:00+08:00",
        "updated": f"2026-12-17T10:{minute:02d}:30+08:00",
    }


def material(rows, *, note="n1", checkpoint="c1", inputs=()) -> dict[str, Any]:
    """Fields as work_session builds them; the window is newest first."""
    return {
        "kind": "work_current_material",
        "work_id": "W",
        "task_material": {"execution_checkpoint": checkpoint},
        "original_inputs": list(inputs),
        "original_request": None,
        "context_note": None if note is None else {"version": 1, "next_steps": [note]},
        "execution_evidence": sorted(rows, key=lambda r: (r["updated"], r["effect_key"]))[::-1],
        "instruction": INSTRUCTION,
    }


class Root:
    """One root's consecutive wakes, composed exactly as turn_execution does."""

    def __init__(self) -> None:
        self.request: tuple[ChatMessage, ...] = ()
        self.hint: dict[str, Any] = {}
        self.stable: tuple[ChatMessage, ...] = ()

    def wake(self, public, fields, pending=frozenset()):
        layout = WakeLayout.resume(self.request if self.hint else (), self.hint)
        message = ChatMessage("user", json.dumps(fields, ensure_ascii=False))
        layout.material, layout.fields, layout.pending = message, fields, set(pending)
        host, count = layout.split((message,))
        host = tuple(replace(m, content="\n\n" + (m.content or "") + "\n\n") for m in host)
        runtime = ChatMessage("user", "<runtime_context>\n{}\n</runtime_context>")
        fork = layout.select(public, host[:count])
        self.hint = layout.hint
        self.stable = host[:count]
        self.request = initial_order(public, (*host, runtime), (), fork)
        return self.request


def blocks(messages, kind):
    out = []
    for m in messages:
        text = (m.content or "").strip()
        if text.startswith('{"kind"') and json.loads(text)["kind"] == kind:
            out.append(json.loads(text))
    return out


def settled_keys(messages):
    return [
        r["effect_key"] for b in blocks(messages, "work_receipts") for r in b["execution_evidence"]
    ]


def public(*lines):
    return (SYSTEM, *(ChatMessage("user", line) for line in lines), ChatMessage("user", "wake"))


def test_l1_l7_rolling_window_is_exact_and_reuses_prefix():
    root = Root()
    rows = [row(f"k{i}", i) for i in range(5)]
    first = root.wake(public("h"), material(rows))
    assert sorted(settled_keys(first)) == sorted(r["effect_key"] for r in rows)
    rows.append(row("k5", 6))
    second = root.wake(public("h"), material(rows))
    # L7: system, chat, material, checkpoint, two receipt blocks and the note stay as a
    # byte-identical prefix; the new receipt follows the unchanged note.
    assert second[:7] == first[:7]
    assert (
        json.loads((second[7].content or "").strip())["execution_evidence"][0]["effect_key"] == "k5"
    )
    assert settled_keys(second).count("k5") == 1
    # L1 with eviction and a pending item: window keeps the newest 4, k6 is pending.
    window = [*rows[-4:], {**row("k6", 7), "pending": True}]
    third = root.wake(public("h"), material(window), pending={"k6"})
    assert sorted(settled_keys(third)) == sorted(r["effect_key"] for r in rows[-4:])
    (live,) = blocks(third, "work_live")
    assert [r["effect_key"] for r in live["execution_evidence"]] == ["k6"]


def test_l2_revision_replaces_old_text():
    root = Root()
    rows = [row(f"k{i}", i) for i in range(4)]
    root.wake(public("h"), material(rows))
    rows[1] = row("k1", 9, "corrected", created=1)
    request = root.wake(public("h"), material(rows))
    wire = "".join(m.content or "" for m in request)
    assert settled_keys(request).count("k1") == 1
    assert '"summary":"corrected"' in wire
    assert wire.count('"effect_key":"k1"') == 1
    assert '"updated":"2026-12-17T10:01:30+08:00"' not in wire
    # The new version is not kept in the old slot: it is now the freshest receipt.
    assert blocks(request, "work_receipts")[-1]["execution_evidence"][-1]["effect_key"] == "k1"


def test_l3_equal_text_is_kept():
    root = Root()
    twins = [row("a", 1, "same"), row("b", 2, "same")]
    chat = public("ok", "x", "ok")
    for _ in range(2):
        request = root.wake(chat, material(twins))
        assert sum((m.content or "") == "ok" for m in request) == 2
        assert sorted(settled_keys(request)) == ["a", "b"]


def test_l4_changed_or_revoked_note_leaves_no_old_text():
    root = Root()
    rows = [row(f"k{i}", i) for i in range(3)]
    root.wake(public("h"), material(rows, note="OLD_NOTE"))
    changed = root.wake(public("h"), material(rows, note="NEW_NOTE"))
    wire = "".join(m.content or "" for m in changed)
    assert "OLD_NOTE" not in wire and wire.count("NEW_NOTE") == 1
    revoked = root.wake(public("h"), material(rows, note=None))
    wire = "".join(m.content or "" for m in revoked)
    assert "NEW_NOTE" not in wire
    assert blocks(revoked, "work_judgment") == [{"kind": "work_judgment", "context_note": None}]


def test_l5_first_difference_ends_reuse():
    root = Root()
    rows = [row(f"k{i}", i) for i in range(6)]
    root.wake(public("h"), material(rows))
    root.wake(public("h"), material([*rows, row("k6", 7)]))
    rows.append(row("k6", 7))
    for changed in (material(rows, checkpoint="c2"), material(rows, inputs=[{"input_id": 1}])):
        again = Root()
        again.request, again.hint = root.request, root.hint
        # Nothing after the first changed block keeps its old place: the result is
        # the same as a root without any previous request.
        assert again.wake(public("h"), changed) == Root().wake(public("h"), changed)


def test_l6_canonical_order_holds_freshest_last():
    rows = [row(f"k{i}", i) for i in range(6)]
    request = Root().wake(public("h"), material(rows))
    kinds = [json.loads((m.content or "").strip())["kind"] for m in request[2:-2]]
    assert kinds == [
        "work_current_material",
        "work_checkpoint",
        "work_receipts",
        "work_receipts",
        "work_judgment",
    ]
    older, newest = blocks(request, "work_receipts")
    assert [r["effect_key"] for r in older["execution_evidence"]] == ["k3", "k2", "k1", "k0"]
    assert [r["effect_key"] for r in newest["execution_evidence"]] == ["k4", "k5"][-HOLD:]


def test_l8_hint_is_positions_only_and_bounded():
    root = Root()
    rows: list[dict[str, Any]] = []
    for i in range(40):
        rows = [*rows, row(f"k{i}", i % 60)][-32:]
        root.wake(public("h", *(f"c{j}" for j in range(i))), material(rows))
        assert set(root.hint) <= {"positions", "public_count"}
        assert len(root.hint["positions"]) == len(root.stable) <= 32 + 3


def test_l9_dynamic_tail_after_stable_blocks():
    root = Root()
    rows = [row(f"k{i}", i) for i in range(3)]
    window = [*rows, {**row("p", 5), "pending": True}]
    request = root.wake(public("h"), material(window), pending={"p"})
    tail = [(m.content or "").strip()[:20] for m in request[-3:]]
    assert tail[0].startswith('{"kind":"work_live"')
    assert tail[1].startswith("<runtime_context>")
    assert request[-1].content == "wake"
