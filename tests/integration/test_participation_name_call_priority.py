"""E2E: participation observation order uses the one name-call rule (#818).

A human row that calls the role by name is observed before newer rows in its scope
(``observation_priority``). That flag reads ``policies.calls_by_name``, the same rule that
makes a standalone name call a direct input, over the row's current message text and its
native mention spans. Before #818 the host used its own substring check over the text plus
the ASR transcript.

Each case seeds a real ledger row in its own group scope, older than a neutral human row
in the same scope. Only the neutral row is reported to the host (``observe_context`` with
``direct=False``), so the case row is hydrated from the ledger without a direct flag: the
path where observation order matters. One real host tick hydrates every scope and runs one
synthetic observation per scope. A priority case is observed first; otherwise the newer
neutral row is.

Failure cases, written before the change (old substring rule result in brackets):

C1  plain Latin call ``Yuki 在吗`` -> priority. [same]
C2  the name inside a longer Latin word ``Yukiko 你好`` -> not priority. [priority]
C3  the name touching a digit ``yuki2 号机呢`` -> not priority. [priority]
C4  the name only inside a native mention of another member, ``@Yuki迷 你看这个``
    -> not priority. [priority]
C5  the same mention plus a real call outside it, ``@Yuki迷 Yuki 你说呢`` -> priority. [same]
C6  a native @ of Yuki herself, ``@Yuki 在吗``: a direct input by ``mentions_bot``, not a
    name call -> not priority. [priority]
C7  CJK alias between CJK characters ``叫由纪来看看`` -> priority. [same]
C8  case folding and mixed scripts: ``YUKI，帮我看看`` and ``问问yuki吧`` -> priority. [same]
C9  a typed ``@Yuki 在吗`` that is not a native mention is a text call -> priority. [same]
C10 the name only in the ASR transcript, not the message text -> not priority, as for
    direct input. [priority]
C11 a Yuki-authored row naming herself is never a human input -> not priority. [same]
C12 a blank entry in the name list matches nothing -> not priority. [every human row was
    priority]. Settings already drop blank ``BOT_ALIASES`` entries.

Facts go to ``test-results/participation-name-call-priority.json``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from tests.conftest import make_settings
from tests.support.canonical_identity import ensure_space
from tests.support.event_seed import seed_event
from tests.support.semantic_participation_host_helpers import _event_and_route, _host, _message

from yuki.config import BotIdentity
from yuki.domain.audio import AudioTranscript, serialize_transcripts
from yuki.domain.conversations import ScopeType

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "participation-name-call-priority.json"
NEUTRAL = "今天天气不错"


def _mention(kind: str, name: str, text: str) -> dict[str, Any]:
    start = text.index("@" + name)
    return {
        "type": "mention",
        "data": {
            "kind": kind,
            "display_name": name,
            "account_id": str(uuid4()),
            "assignment_id": str(uuid4()),
            "person_id": None,
            "presence_id": str(uuid4()) if kind == "yuki" else None,
            "text_start": start,
            "text_end": start + len(name) + 1,
            "source": {"platform": "qq"},
        },
    }


def _case(label, text, priority, *, mention=None, transcript=None, yuki=False):
    fields: dict[str, Any] = {}
    if mention is not None:
        fields["segments"] = (_mention(*mention, text),)
    if transcript is not None:
        fields["audio_transcript"] = serialize_transcripts(
            (AudioTranscript("current", 0, transcript),)
        )
    return {"label": label, "text": text, "priority": priority, "yuki": yuki, "fields": fields}


CASES = (
    _case("C1", "Yuki 在吗", True),
    _case("C2", "Yukiko 你好", False),
    _case("C3", "yuki2 号机呢", False),
    _case("C4", "@Yuki迷 你看这个", False, mention=("member", "Yuki迷")),
    _case("C5", "@Yuki迷 Yuki 你说呢", True, mention=("member", "Yuki迷")),
    _case("C6", "@Yuki 在吗", False, mention=("yuki", "Yuki")),
    _case("C7", "叫由纪来看看", True),
    _case("C8a", "YUKI，帮我看看", True),
    _case("C8b", "问问yuki吧", True),
    _case("C9", "@Yuki 在吗", True),
    _case("C10", "听听这个", False, transcript="Yuki 你听到了吗"),
    _case("C11", "Yuki 在这里", False, yuki=True),
)


async def _scene(database, host, group: str, case: dict[str, Any]) -> tuple[str, int, int]:
    async with database.immediate_session() as session:
        await ensure_space(session, group, name=f"name-call-{case['label']}")
    sender = "8000" if case["yuki"] else "1001"
    row, _ = await seed_event(
        host.ledger,
        bot_user_id="8000",
        origin_key=str(uuid4()),
        scope_type=ScopeType.GROUP,
        sender_user_id=sender,
        direction="outbound" if case["yuki"] else "inbound",
        content=case["text"],
        group_id=group,
        occurred_at=datetime.now(UTC) - timedelta(seconds=45),
        **case["fields"],
    )
    neutral = await _event_and_route(
        database, host.ledger, group=group, content=NEUTRAL, age_seconds=35
    )
    assert neutral.canonical_conversation_id == row.canonical_conversation_id
    host.observe_context(_message(neutral), direct=False)
    return row.canonical_conversation_id, row.id, neutral.id


async def _first_focus(database, tmp_path, cases, base: int, *, names=None) -> list[dict]:
    host, _ = await _host(database, tmp_path, observer=True)
    if names is not None:
        host.settings.character_identity = BotIdentity("Yuki", names)
    try:
        scenes = {}
        for index, case in enumerate(cases):
            conversation, row, neutral = await _scene(database, host, str(base + index), case)
            scenes[conversation] = (case, row, neutral)
        await host.tick()
        first: dict[str, str] = {}
        for snapshot in host._observer.calls:
            first.setdefault(snapshot.scope.conversation_id, snapshot.focus.ref.event_id)
    finally:
        await host.close()
    results = []
    for conversation, (case, row, neutral) in scenes.items():
        observed = first.get(conversation)
        results.append(
            {
                "case": case["label"],
                "text": case["text"],
                "native_mention": bool(case["fields"].get("segments")),
                "asr_only": "audio_transcript" in case["fields"],
                "yuki_authored": case["yuki"],
                "expected_first": "case" if case["priority"] else "neutral",
                "observed_first": {f"event:{row}": "case", f"event:{neutral}": "neutral"}.get(
                    observed or "", observed
                ),
            }
        )
    return results


async def test_observation_priority_follows_the_policy_name_call_rule(database, tmp_path):
    results = await _first_focus(database, tmp_path, CASES, 6100)
    blank = await _first_focus(
        database,
        tmp_path,
        (_case("C12", "今天吃什么", False),),
        6200,
        names=("Yuki", "由纪", "", "  "),
    )
    configured = make_settings(database.url, bot_aliases_csv=" , ,由纪").character_identity
    results.append(
        {
            "case": "C12-settings",
            "aliases": list(configured.aliases),
            "expected_first": "no blank alias",
            "observed_first": (
                "no blank alias"
                if all(alias.strip() for alias in configured.aliases)
                and "由纪" in configured.aliases
                else "blank alias kept"
            ),
        }
    )
    results.extend(blank)
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps({"cases": results}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    assert [(r["case"], r["observed_first"]) for r in results] == [
        (r["case"], r["expected_first"]) for r in results
    ]
