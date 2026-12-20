"""Paired root wakes: incorrect neighboring branch, shared vs private cuts, rolling
lost windows, drifting chat, stale marks, duplicate triggers, leaks and disabled/mixed P.
Exercise actual scheduler, journal and HTTP serializers. No provider hit claims.

Full window (2026-12-18, root 52755127, "满窗修复" in
docs/history/2026-12/Yuki-多Work唤醒上下文装配任务书-2026-12-17.md). One paired root settles
more than 32 receipts, then wakes again and again with 2-8 new receipts each time, its
own sends and another member's chat in between. Failure cases, written before the fix:

* N1 Once the window is full, a wake reuses no private token of an earlier request: the
     block the window cut short is sent again after the newer public messages, and so is
     everything behind it.
* N2 The settled receipts of a wake are not exactly its window snapshot.
* N3 A public message is missing, repeated or out of order, or a block kept in place does
     not stay ahead of the public messages that arrived after it.
* N4 The layout does not follow the documented walk: old blocks keep their place exactly
     when the identical prefix (a cut block's leading rows included) outweighs the public
     messages not matched yet, S > D.
* N5 The hint holds anything but positions and the public count, or more positions than
     settled receipts plus three.
* N6 The same story run twice records anything differently: positions, seen, kept, S, D,
     block rows, the normalized body digest or the hit.
The hit follows simcore DEEPSEEK_FLASH (F1, 2026-12-17): longest token prefix shared with
any earlier request, 128-token units minus the last full block. 256-character chunks of
the canonical wire items stand in for tokens, as in test_work_three_root_trace_e2e.
"""

import hashlib
import json
import re
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import MemorySender
from tests.integration.test_work_three_root_trace_e2e import _items
from tests.integration.test_work_wake_cache_layout_e2e import (
    HISTORY,
    NOTE_MARK,
    PUBLIC_CHECKPOINT,
    START_A,
    Story,
    _begin,
    _notes,
    _start,
    _text,
)
from tests.integration.test_work_wake_rule_e2e import _calls
from tests.support.canonical_identity import ensure_person
from tests.support.commands_and_chat_helpers import inbound
from tests.support.correctness_wire import KINDS

from yuki.domain.messages import ChatMessage
from yuki.model_runtime.capacity import estimate_request_tokens, message_token_cost
from yuki.persistence.database import Database
from yuki.runtime.work_layout import WakeLayout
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


# ------------------------------------------------------------------ full window

# set_short_note calls of each wake's activation; with its send and wait it settles
# 2-8 receipts that the next wake shows.
NOTES = (0, 6, 0, 1, 0, 0)
OWN = "SEND_{n} progress: " + "vendor quote compared; " * 15
OTHER = "OTHER_{n} " + "anyone up for lunch on friday near the station? " * 16
PRIVATE = {"work_current_material", "work_checkpoint", "work_receipts", "work_judgment"}
# Clock readings and random identities vary run to run; positions do not.
VOLATILE = (
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"), "<uuid>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?"), "<t>"),
    (re.compile(r"\[\d{2}:\d{2}:\d{2}｜"), "[<t>｜"),
    (re.compile(r"\b1\d{9}(?:\.\d+)?\b"), "<epoch>"),
)


def _block_tokens(value: dict[str, Any]) -> int:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return message_token_cost(ChatMessage("user", text)).items.tokens


def _documented_walk(previous, hint, public, singles, rows) -> dict[str, Any]:
    """The walk as main-agent-runtime.md states it, written apart from work_layout.

    Public messages by index; material, checkpoint and note by kind and full text; a
    receipt by its effect_key and full row. Stop at the first difference; a receipts
    block cut short keeps its identical leading rows.
    """
    positions = hint.get("positions", [])
    end = len(public) - 1
    seen = kept = cut = reusable = 0
    for message in previous:
        if kept < len(positions) and positions[kept] == seen:
            old = json.loads(message.content or "")
            if old["kind"] != "work_receipts":
                if old != singles[old["kind"]]:
                    break
                reusable += _block_tokens(old)
                kept += 1
                continue
            same = []
            for item in old["execution_evidence"]:
                if rows.get(item["effect_key"]) != item:
                    break
                same.append(item)
            if same:
                reusable += _block_tokens({**old, "execution_evidence": same})
                kept += 1
            if len(same) < len(old["execution_evidence"]):
                cut = len(same)
                break
        elif seen == end or message != public[seen]:
            break
        else:
            seen += 1
    delta = sum(message_token_cost(m).items.tokens for m in public[seen:-1])
    return {"seen": seen, "kept": kept, "cut_rows": cut, "S": reusable, "D": delta}


def _shape(message: ChatMessage) -> str:
    block = json.loads((message.content or "").strip())
    kind = block["kind"].removeprefix("work_")
    rows = block.get("execution_evidence")
    return f"{kind}:{len(rows)}" if rows is not None else kind


def _digest(body: dict[str, Any]) -> str:
    text = json.dumps(body, ensure_ascii=False, sort_keys=True)
    for pattern, placeholder in VOLATILE:
        text = pattern.sub(placeholder, text)
    return hashlib.sha256(text.encode()).hexdigest()


async def _other(s, person: str, label: str, hours: float, text: str, *, mention: bool) -> None:
    """Another group member; a mention gets an ordinary chat request, otherwise none."""
    s.plan(label, hours, ())
    env = s.env
    message = replace(
        inbound(text, message_id=label, user_id="10002", group_id="20001", mentions_bot=mention),
        bot_user_id="80001",
        person_id=person,
        space_id=env.space,
        conversation_id=env.context.conversation_id,
        presence_id=env.presence,
    )
    await s.harness.processor.handle(message, MemorySender())


async def _full_window_run(database, tmp_path, monkeypatch) -> dict[str, Any]:
    s = Story(database, tmp_path, "deepseek", monkeypatch)
    walks: dict[str, dict[str, Any]] = {}
    select, split = WakeLayout.select, WakeLayout.split

    def record_select(layout, public, singles, rows):
        blocks = select(layout, public, singles, rows)
        walk = _documented_walk(layout.previous, layout.hint, public, singles, rows)
        walks[s.label] = {**walk, "kept_by_code": len(blocks)}
        return blocks

    def record_split(layout, host, public):
        messages, fork = split(layout, host, public)
        stable = messages[: len(layout.hint["positions"])]
        walks[s.label].update(hint=layout.hint, fork=fork, blocks=[_shape(m) for m in stable])
        return messages, fork

    monkeypatch.setattr(WakeLayout, "select", record_select)
    monkeypatch.setattr(WakeLayout, "split", record_split)
    await s.open()
    async with s.database.immediate_session() as writer:
        other = await ensure_person(writer, "10002")
    try:
        seed = _calls(("send", {"text": HISTORY}, "seed-history"))
        await s.turn("seed", 0, "Please record this.", seed)
        begin = _start("startA", "PROJECT_A compare vendor quotes")
        await s.turn("startA", 0.1, START_A, begin, _notes("startA", 30), s.wait(1, "startA-wait"))
        for n, notes in enumerate(NOTES, 1):
            script = [_notes(f"W{n}", notes)] if notes else []
            script += [
                _calls(("send", {"text": OWN.format(n=n)}, f"W{n}-send")),
                s.wait(n + 1, "w"),
            ]
            assert await s.wake(f"W{n}", n, *script) == 1
            await _other(s, other, f"other{n}", n + 0.5, OTHER.format(n=n), mention=n % 2 == 0)
    finally:
        await s.close()
        await s.database.close()
    return _full_window_report(s, walks)


def _full_window_report(s, walks) -> dict[str, Any]:
    table: dict[str, Any] = {}
    trie: dict[str, Any] = {}
    wakes, failures = [], []
    previous_window: list[str] = []
    for label, item in zip(s.labels, s.sent, strict=True):
        keys = _items(item["body"], table)
        chunks = [(c, n, table[k]["kind"]) for k in keys for c, n in table[k]["chunks"]]
        node, lcp = trie, 0
        for chunk, tokens, _ in chunks:
            if chunk not in node:
                break
            node, lcp = node[chunk], lcp + tokens
        hit = max(0, lcp - 128) // 128 * 128
        end = private = 0
        for _, tokens, kind in chunks:
            end += tokens
            if end > hit:
                break
            private += tokens if kind in PRIVATE else 0
        node = trie
        for chunk, _, _ in chunks:
            node = node.setdefault(chunk, {})
        request = item["request"]
        text = _text(request.messages)
        if label not in walks or any(w["wake"] == label for w in wakes):
            continue
        walk = walks[label]
        snapshot = next(x for x in s.evidence if x["label"] == label)
        window = [k for k in snapshot["window"] if k not in snapshot["pending"]]
        total = sum(n for _, n, _ in chunks)
        row = {
            "wake": label,
            "window": len(window),
            "settled_new": len(set(window) - set(previous_window)),
            "evicted": len(set(previous_window) - set(window)),
            "public_count": walk["hint"]["public_count"],
            "positions": walk["hint"]["positions"],
            "fork": walk["fork"] is not None,
            "seen": walk["seen"],
            "kept": walk["kept"],
            "cut_rows": walk["cut_rows"],
            "S": walk["S"],
            "D": walk["D"],
            "decision": "keep" if walk["kept_by_code"] else "relay",
            "blocks": walk["blocks"],
            "body_sha256": _digest(item["body"]),
            "input": total,
            "lcp": lcp,
            "hit": hit,
            "miss": total - hit,
            "private_reused": private,
        }
        wakes.append(row)
        previous_window = window
        # N2: exactly the window snapshot.
        shown = [
            r["effect_key"]
            for m in request.messages
            if (m.content or "").strip().startswith('{"kind":"work_receipts"')
            for r in json.loads((m.content or "").strip())["execution_evidence"]
        ]
        if sorted(shown) != sorted(window):
            failures.append(f"N2 {label} settled receipts differ from the window")
        # N3: every earlier public message once, in order; kept blocks stay ahead of the
        # chat that arrived since the last wake.
        n = int(label[1:])
        emitted = [f"{who}_{i}" for i in range(1, n) for who in ("SEND", "OTHER")]
        markers = re.findall(r"(?:SEND|OTHER)_\d+", text)
        if markers != emitted:
            failures.append(f"N3 {label} public messages {markers} != {emitted}")
        if walk["kept_by_code"] and emitted:
            if text.index("work_current_material") > text.index(emitted[-2]):
                failures.append(f"N3 {label} kept blocks moved behind newer chat")
        # N4: the code keeps blocks exactly as the documented walk says.
        expected = walk["kept"] if walk["S"] > walk["D"] else 0
        if walk["kept_by_code"] != expected:
            failures.append(f"N4 {label} code kept {walk['kept_by_code']}, walk {expected}")
        # N5: positions and the public count only, bounded by the window.
        hint = walk["hint"]
        if set(hint) != {"positions", "public_count"} or not (
            len(hint["positions"]) == len(walk["blocks"]) <= len(window) + 3
        ):
            failures.append(f"N5 {label} hint {hint}")
        # N1: after the window is full every wake reuses private tokens.
        if row["evicted"] and not private:
            failures.append(f"N1 {label} reused no private token after the window was full")
    return {"wakes": wakes, "failures": failures}


async def test_full_window_wakes_keep_reusing(database, tmp_path, _database_template):
    with pytest.MonkeyPatch.context() as patch:
        first = await _full_window_run(database, tmp_path / "first", patch)
    path = tmp_path / "second.db"
    path.write_bytes(_database_template.read_bytes())
    with pytest.MonkeyPatch.context() as patch:
        second = await _full_window_run(
            Database(f"sqlite+aiosqlite:///{path.as_posix()}"), tmp_path / "second", patch
        )
    full = [w for w in first["wakes"] if w["evicted"]]
    reused = [w["private_reused"] for w in full]
    report = {
        "about": (
            "One paired root on DeepSeek Responses: 30 receipts at its start, then six "
            "business_resume wakes settling 2-8 receipts each, its own send and another "
            "member's chat between wakes. Per wake: hint positions, the documented walk "
            "(seen, kept, cut_rows, S, D), the stable blocks with their rows, a digest of "
            "the HTTP body with clock readings and random IDs masked, and the DEEPSEEK_FLASH "
            "hit against every earlier request of the run (256-character chunks)."
        ),
        "wakes": first["wakes"],
        "failures": first["failures"],
        "runs_identical": first == second,
        "full_window_wakes": [w["wake"] for w in full],
        "private_reused_after_full": reused,
        "passed": not first["failures"] and first == second and len(full) >= 4 and all(reused),
    }
    _artifact("full-window", report)
    assert not first["failures"], first["failures"]
    assert first == second, "N6 the second run recorded something else"
    assert len(full) >= 4 and all(2 <= w["settled_new"] <= 8 for w in full), full
    assert any(w["cut_rows"] and w["decision"] == "keep" for w in full), full
