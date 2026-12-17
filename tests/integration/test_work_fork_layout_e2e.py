"""Paired root wakes: incorrect neighboring branch, shared vs private cuts, rolling
lost windows, drifting chat, stale marks, duplicate triggers, leaks and disabled/mixed P.
Exercise actual scheduler, journal and HTTP serializers. No provider hit claims.
"""

import json
from functools import partial
from pathlib import Path

import pytest
from tests.integration.test_work_wake_cache_layout_e2e import (
    NOTE_MARK,
    PUBLIC_CHECKPOINT,
    Story,
    _begin,
    _notes,
    _start,
    _text,
)
from tests.support.correctness_wire import KINDS

from yuki.model_runtime.capacity import estimate_request_tokens, message_token_cost
from yuki.time.formatting import view_moment


def _prefix(before, after, *, explicit):
    tokens = 0
    for left, right in zip(before, after, strict=False):
        if left != right or (explicit and left.cache_breakpoint != right.cache_breakpoint):
            break
        tokens += message_token_cost(right).items.tokens
    return tokens


async def _switch(s):
    await _begin(s, children=False)
    await s.turn(
        "startB",
        0.2,
        "Please also handle B",
        _start("startB", "PROJECT_B track the parcel"),
        _notes("startB", 4),
        s.wait(2, "startB-wait"),
    )
    assert await s.wake("A1", 1, s.wait(4, "A1-wait")) == 1
    assert await s.wake("B1", 2, s.wait(5, "B1-wait")) == 1
    await s.turn("X", 3, "SHORT_CHAT_123")
    await s.reopen()
    assert await s.wake("A2", 4, s.wait(6, "A2-wait")) == 1
    assert await s.wake("B2", 5, s.wait(100, "B2-wait")) == 1
    await s.turn("Z", 5.5, "NEXT_CHAT_789")
    assert await s.wake("A3", 6, _notes("A3", 30), s.wait(7, "A3-wait")) == 1
    for n in range(4, 7):
        assert await s.wake(f"A{n}", n + 3, _notes(f"A{n}", 1), s.wait(n + 4, f"A{n}-wait")) == 1
    await s.turn("long", 9.5, "LONG_CHAT_" + "长聊天" * 5500)
    assert await s.wake("A7", 10, s.wait(11, "A7-wait")) == 1
    await s.turn("Y", 10.5, "CORRECTION_456")
    assert await s.wake("A8", 11, s.wait(12, "A8-wait")) == 1


@pytest.mark.parametrize("kind", list(KINDS))
async def test_multi_work_chat_return(database, tmp_path, kind, monkeypatch):
    if kind == "responses":
        cls, vendor, protocol = KINDS[kind]
        monkeypatch.setitem(
            KINDS, kind, (partial(cls, prompt_cache_breakpoints=True), vendor, protocol)
        )
    s = Story(database, tmp_path, kind, monkeypatch)
    await s.open()
    try:
        await _switch(s)
    finally:
        await s.close()
        await s.database.close()
    report = {}
    previous = {}
    current_head = {}
    actual_paths = []
    shared_paths = []
    for label, item, raw in zip(s.labels, s.sent, s.raw, strict=True):
        wire = json.dumps(item["body"], ensure_ascii=False)
        messages = item["request"].messages
        if label in {"X", "Y", "Z", "long", "B1", "B2"}:
            assert NOTE_MARK not in wire
        if (
            label not in {"A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8", "B1", "B2"}
            or label in report
        ):
            actual_paths.append(messages)
            # Preserve the ordinary tool-turn tail on each counterfactual chain.
            base = current_head.get(label[0], ())
            shared_paths.append((*base, *messages[len(base) :]) if label in report else messages)
            continue
        request = item["request"]
        public, host, inputs = s.layouts[request.request_chain_id]
        fork = s.forks[request.request_chain_id]
        ordinary = (*public[:-1], *host, public[-1], *inputs)
        prior = previous.get(label[0], ())
        shared = current_head.get(label[0], ())
        report[label] = {
            "fork": fork,
            "tokens": sum(message_token_cost(m).items.tokens for m in messages),
            "http_bytes": len(raw),
            # Same tools and model. Compare the content prefix across all past
            # paths separately from marker-sensitive same-root comparisons.
            "best_earlier_content": max(
                _prefix(path, messages, explicit=False) for path in actual_paths
            ),
            "public_first_best_earlier_content": max(
                _prefix(path, ordinary, explicit=False) for path in shared_paths
            ),
            "vs_last_same_root": _prefix(prior, messages, explicit=kind == "responses"),
            "always_public_first_vs_same_root": _prefix(
                shared, ordinary, explicit=kind == "responses"
            ),
            "stable_receipt_groups": wire.count("work_receipts"),
        }
        actual_paths.append(messages)
        shared_paths.append(ordinary)
        previous[label[0]] = messages
        current_head[label[0]] = ordinary
        assert wire.count("SHORT_CHAT_123") == int(label not in {"A1", "B1"})
        assert wire.count("NEXT_CHAT_789") == int(label in {"A3", "A4", "A5", "A6", "A7", "A8"})
        assert wire.count("LONG_CHAT_") == int(label in {"A7", "A8"})
        assert wire.count("CORRECTION_456") == int(label == "A8")
        assert wire.count(NOTE_MARK) == int(label.startswith("A"))
        assert (
            wire.index("work_current_material")
            < wire.index("work_receipts")
            < wire.index(r"<runtime_context>\n")
        )
        if fork:
            assert wire.index("work_current_material") < wire.index(
                "CORRECTION_456" if label == "A8" else "SHORT_CHAT_123"
            )
        if label in {"A2", "B2", "A3"}:
            assert (
                wire.index("work_receipts")
                < wire.index("SHORT_CHAT_123")
                < wire.rindex("work_receipts")
            )
        if label == "A3":
            boundary = (
                next(i for i, m in enumerate(prior) if "SHORT_CHAT_123" in (m.content or "")) + 1
            )
            assert prior[:boundary] == messages[:boundary]
            assert wire.index("work_receipts", wire.index("SHORT_CHAT_123")) < wire.index(
                "NEXT_CHAT_789"
            )
        if label == "A7":
            assert wire.index("LONG_CHAT_") < wire.index("work_current_material")
        if kind == "responses":
            points = [
                block
                for entry in item["body"]["input"]
                if isinstance(entry.get("content"), list)
                for block in entry["content"]
                if "prompt_cache_breakpoint" in block
            ]
            assert len(points) == 3
            # The last stable block: the note, or receipts that arrived after an unchanged note.
            assert '"kind":"work_judgment"' in points[-1]["text"] or (
                '"kind":"work_receipts"' in points[-1]["text"]
                and wire.index("work_judgment") < wire.rindex("work_receipts")
            )
        if kind == "deepseek":
            assert "prompt_cache_breakpoint" not in wire
        snapshot = next(x for x in s.evidence if x["label"] == label)
        receipts = [
            json.loads(m.content)
            for m in host
            if (m.content or "")
            .strip()
            .startswith(('{"kind":"work_receipts"', '{"kind":"work_live"'))
        ]
        visible = [r["effect_key"] for group in receipts for r in group["execution_evidence"]]
        assert sorted(visible) == sorted(snapshot["window"])
        # B1: settled receipts sit only in work_receipts, pending ones only in work_live,
        # and each settled receipt shows its own row's stored times.
        pending = set(snapshot["pending"])
        settled = [
            r
            for group in receipts
            if group["kind"] == "work_receipts"
            for r in group["execution_evidence"]
        ]
        assert sorted(r["effect_key"] for r in settled) == sorted(set(snapshot["window"]) - pending)
        for r in settled:
            created, updated = snapshot["times"][r["effect_key"]]
            assert (r["created"], r["updated"]) == (view_moment(created), view_moment(updated))
    _artifact(kind, report)
    assert len(report) == 10
    for label in ("A2", "B2", "A8"):
        row = report[label]
        assert row["fork"] and row["vs_last_same_root"] > row["always_public_first_vs_same_root"], (
            report
        )
    assert sum(r["best_earlier_content"] for r in report.values()) > sum(
        r["public_first_best_earlier_content"] for r in report.values()
    )
    assert report["A7"]["fork"] is None
    assert report["A6"]["stable_receipt_groups"] >= 2


async def test_fork_public_compaction(database, tmp_path, monkeypatch):
    s = Story(database, tmp_path, "deepseek", monkeypatch)
    await s.open()
    try:
        # A long earlier public history makes P worth buying: the next request after P
        # is far below a trigger the wake crosses, so P is bought whether or not the
        # compaction precheck runs. The later chat stays short so the wake keeps its fork.
        await s.turn("bulk", 0, "BULK_HISTORY " + "lamp " * 18000)
        await _begin(s, children=False)
        assert await s.wake("first", 1, s.wait(3, "first-wait")) == 1
        await s.turn("chat", 2, "PUBLIC_UPDATE_987")
        sent = [*s.sent, *s.wire.sent]
        s.settings.context_compact_trigger_tokens = (
            estimate_request_tokens(sent[s.labels.index("first")]["request"]) + 1
        )
        await s.reopen()
        assert await s.wake("compact", 3, s.wait(4, "compact-wait")) == 1
        s.settings.context_compact_trigger_tokens = 96000
        await s.reopen()
        await s.turn("later", 3.5, "NEW_AFTER_P_321")
        assert await s.wake("afterP", 4, s.wait(5, "afterP-wait")) == 1
    finally:
        await s.close()
        await s.database.close()
    assert any(s.forks.values())
    public = s.sent[s.labels.index("public_compact")]["request"].messages
    assert "PUBLIC_UPDATE_987" in _text(public)
    assert NOTE_MARK not in _text(public) and "work_receipts" not in _text(public)
    after = s.sent[s.labels.index("compact")]["request"].messages
    text = _text(after)
    assert text.count(NOTE_MARK) == text.count(PUBLIC_CHECKPOINT) == 1
    assert "PUBLIC_UPDATE_987" not in text
    assert s.labels.count("public_compact") == 1
    later = _text(s.sent[s.labels.index("afterP")]["request"].messages)
    assert (
        later.count(NOTE_MARK)
        == later.count(PUBLIC_CHECKPOINT)
        == later.count("NEW_AFTER_P_321")
        == 1
    )
    assert "PUBLIC_UPDATE_987" not in later
    _artifact("compact", {"calls": s.labels, "public_messages": len(public), "after": len(after)})


def _artifact(name, data):
    path = Path("test-results/work-fork-layout") / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")
