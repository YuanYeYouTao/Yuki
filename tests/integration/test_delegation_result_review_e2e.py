"""What get_tasks(id=delegation record) calls this round's result, and how its pages end (#843).

Real TLS Bot device socket, SQLite Work, the real Work control tool (``tool_outcome``)
and the host's frozen ``get_tasks`` schema. The native side is the existing protocol-5
double (``Device`` of the next-result E2E: Claude-like, declares ``followup`` and its
held owners). No model, no paid call, no user data. Failure cases written before any
implementation:

Result visibility (review 1)

- R1 the same Person reads the record from another of their conversations: the
  directory gives ``result_ref`` and get_tasks gives card and timeline, but no
  ``result`` (it is looked up only through the local tree);
- R2 another Person (or an untrusted source) reads card, timeline, result or
  ``result_ref`` of the record;
- R3 any reader sees private fields with the result: ``checkpoint``,
  ``checkpoint_revision``, ``checkpoint_status``, ``published_revision``,
  ``notified_revision``, ``cache_samples``;
- R4 the owner's own tree read changes (control).

Current round (review 2)

- C1 the native owner starts a turn by itself after the result (followup): the record
  runs again but get_tasks still shows the earlier completed result as ``result``;
- C2 the parent resumes the record and the native side takes it: same as C1;
- C3 the running record lists a ``result_ref`` (control: watermark != revision);
- C4 the followup's / resume's own result does not replace the earlier one once
  it is published;
- C5 a resume refused before registration (``connector_outdated``) restores the
  record; its result vanishes, or ``result_ref.revision`` reports the restored
  watermark instead of the revision the result was really published at (the
  ``worker-result:<id>:<rev>`` notice), or the private ``published_revision`` shows.

After-result anchor (review 3)

- A1 result R, then progress, then R re-sent under a new event ID (the record is not
  settled again, no new notice): ``after_result`` restarts at the re-sent R and
  reports no progress;
- A2 a resume refused before registration writes no event: the anchor and the count
  stay the same (control);
- A3 a resume the connector refuses with a receipt ends the record without any
  completed event of its own: the earlier round's completed becomes its anchor and
  the status line claims progress after this round's result;
- A4 nothing of this wakes the parent (one ``worker-result`` notice per real result).

Timeline pages (review 4)

- P1 ``next_cursor`` is not accepted verbatim by the declared ``get_tasks.cursor``
  (string) schema;
- P2 a last page that is exactly full still returns a ``next_cursor``, costing one
  more read that returns nothing;
- P3 paging skips or repeats an event, or the first page is not the newest.

Artifacts (no Person or Work IDs): ``test-results/qa/delegation-result-review/*.json``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from sqlalchemy import select
from tests.integration.test_delegation_next_result_e2e import Device
from tests.integration.test_external_agent_bridge import accepted_work, directory, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate, _row
from tests.integration.test_work_reply_ownership_e2e import _control, _event, _scope

from yuki.capabilities.validation import JsonSchemaCapabilityValidator
from yuki.runtime.work_control import work_control_tools
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs

OUT = Path(__file__).resolve().parents[2] / "test-results" / "qa" / "delegation-result-review"
PRIVATE = frozenset(
    {
        "checkpoint",
        "checkpoint_revision",
        "checkpoint_status",
        "published_revision",
        "notified_revision",
        "cache_samples",
    }
)


def write(case: str, facts: dict[str, Any], names: dict[str, str]) -> None:
    text = json.dumps(facts, indent=2, ensure_ascii=False, sort_keys=True)
    for identity, label in names.items():
        text = text.replace(identity, label)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{case}.json").write_text(text + "\n", encoding="utf-8")


async def tasks(control, args: dict[str, Any], key: str) -> dict[str, Any]:
    outcome = await control.tool_outcome("get_tasks", args, key)
    assert outcome.ok, outcome
    return outcome.data


def result_of(view: dict[str, Any]) -> dict[str, Any] | None:
    result = view.get("result")
    if result is None:
        return None
    return {
        "state": result.get("state"),
        "text": result.get("text"),
        "private": sorted(PRIVATE & set(result)),
    }


async def ref_of(control, root: str, record: str, key: str) -> dict[str, Any] | None:
    page = await tasks(control, {"parent": root, "status": "all", "limit": 50}, key)
    (row,) = [item for item in page["tasks"] if item["id"] == record]
    return row.get("result_ref")


async def notices(bridge, parent: str, record: str) -> list[int]:
    async with bridge.database.read_session() as reader:
        keys = await reader.scalars(
            select(inputs.c.source_key).where(
                inputs.c.work_id == parent,
                inputs.c.source_key.like(f"worker-result:{record}:%"),
            )
        )
        return sorted(int(key.rsplit(":", 1)[1]) for key in keys)


async def set_scope_declared(peer: Device, declared: bool) -> None:
    """The live connector states (or stops stating) ``scope``; resume reads it."""
    row = peer.instance()
    if not declared:
        row = {**row, "capabilities": [c for c in peer.capabilities if c != "scope"]}
    peer.catalog_ready.clear()
    await peer.socket.send(json.dumps({"type": "catalog", "instances": [row]}))
    async with asyncio.timeout(5):
        await peer.catalog_ready.wait()


def card_anchor(card: dict[str, Any]) -> dict[str, Any]:
    after = card.get("after_result")
    return {
        "state": card["state"],
        "status_line": card["status_line"],
        "after_result": None
        if after is None
        else {"events": after["events"], "first_cursor": after["first_cursor"]},
    }


async def test_same_person_reads_the_published_result_from_another_conversation(bridge):
    """R1–R4."""
    peer = await Device(bridge).start()
    try:
        instance, _ = await directory(bridge)
        async with accepted_work(bridge) as control:
            root = control.current["id"]
            record, operation = await _delegate(bridge, control, instance, key="r1", cwd="/r")
            await peer.fact(operation.id, "completed", {"status": "completed", "text": "R1"})
            owner = await tasks(control, {"id": record}, "owner")
            reads: dict[str, Any] = {
                "owner_tree": {
                    "card": "card" in owner,
                    "result": result_of(owner),
                    "result_ref": await ref_of(control, root, record, "owner-ref") is not None,
                }
            }
        repository = WorkRepository(bridge.database)
        # qq private: the same Person (10001) in another conversation; telegram 10001
        # unmerged: another Person.
        for name, platform in (("same_person", "qq"), ("other_person", "telegram")):
            event = await _event(bridge.database, await _scope(bridge.database, platform), name)
            observer = await _control(repository, event, name, start=False)
            try:
                view = await tasks(observer, {"id": record}, f"{name}-id")
                reads[name] = {
                    "card": "card" in view,
                    "timeline": "timeline" in view,
                    "result": result_of(view),
                    "result_ref": await ref_of(observer, root, record, f"{name}-ref")
                    is not None,
                }
            finally:
                await repository.release(observer.lease)
        write("visibility", reads, {record: "<record>", root: "<root>"})
        published = reads["owner_tree"]["result"]
        assert published is not None and published["state"] == "completed"
        assert reads == {
            "owner_tree": {"card": True, "result": published, "result_ref": True},
            "same_person": {
                "card": True,
                "timeline": True,
                "result": published,
                "result_ref": True,
            },
            "other_person": {
                "card": False,
                "timeline": False,
                "result": None,
                "result_ref": False,
            },
        }
        assert published["private"] == []
    finally:
        await peer.close()


async def test_a_running_round_never_shows_the_earlier_result(bridge):
    """C1–C5."""
    peer = await Device(bridge).start()
    try:
        instance, _ = await directory(bridge)
        async with accepted_work(bridge) as control:
            root = control.current["id"]
            record, operation = await _delegate(bridge, control, instance, key="c1", cwd="/c")
            facts: dict[str, Any] = {}

            async def look(step: str) -> None:
                view = await tasks(control, {"id": record}, f"look-{step}")
                row = await _row(bridge, record)
                facts[step] = {
                    "record": [row["state"], row["reason"]],
                    "card_state": view["card"]["state"],
                    "result": result_of(view),
                    "result_ref": await ref_of(control, root, record, f"ref-{step}"),
                    "notices": await notices(bridge, root, record),
                }

            await peer.fact(operation.id, "completed", {"status": "completed", "text": "R1"})
            await look("published")
            await set_scope_declared(peer, False)
            refused = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": record, "text": "more"}, "refused"
            )
            await settled(bridge)
            facts["refused_resume"] = refused.error_code
            await look("after_refused_resume")
            await set_scope_declared(peer, True)
            await peer.fact(
                operation.id, "progress", {"status": "running", "self_started": True}, turn="t1"
            )
            await look("followup_running")
            await peer.fact(
                operation.id, "completed", {"status": "completed", "text": "T1"}, turn="t1"
            )
            await look("followup_published")
            resumed = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": record, "text": "again"}, "resume"
            )
            await settled(bridge)
            facts["resume"] = resumed.ok
            await look("resume_running")
            resume_op = [c for c in peer.commands if c["action"] == "prompt"][-1]["id"]
            await peer.fact(resume_op, "completed", {"status": "completed", "text": "R2"})
            await look("resume_published")
        write("current-round", facts, {record: "<record>", root: "<root>"})

        def text(step: str) -> str:
            return facts[step]["result"]["text"]

        r1 = facts["published"]
        assert r1["result"] is not None and "R1" in text("published")
        assert r1["result_ref"]["revision"] == r1["notices"][-1]
        assert facts["refused_resume"] == "connector_outdated"
        refused_facts = facts["after_refused_resume"]
        observed = {
            # C5: the restored record keeps its result at the revision it was published at.
            "refused_result": refused_facts["result"],
            "refused_ref_revision": (refused_facts["result_ref"] or {}).get("revision"),
            # C1/C2: a running round shows no earlier result as its own.
            "followup_running": [
                facts["followup_running"]["card_state"],
                facts["followup_running"]["result"],
                facts["followup_running"]["result_ref"],
            ],
            "resume_running": [
                facts["resume_running"]["card_state"],
                facts["resume_running"]["result"],
                facts["resume_running"]["result_ref"],
            ],
            # C4: each published round shows its own result, at its notice revision.
            "followup_text_is_t1": "T1" in text("followup_published"),
            "followup_ref_revision": facts["followup_published"]["result_ref"]["revision"],
            "resume_text_is_r2": "R2" in text("resume_published"),
            "resume_ref_revision": facts["resume_published"]["result_ref"]["revision"],
        }
        assert observed == {
            "refused_result": r1["result"],
            "refused_ref_revision": r1["notices"][-1],
            "followup_running": ["running", None, None],
            "resume_running": ["running", None, None],
            "followup_text_is_t1": True,
            "followup_ref_revision": facts["followup_published"]["notices"][-1],
            "resume_text_is_r2": True,
            "resume_ref_revision": facts["resume_published"]["notices"][-1],
        }
        assert all(not step["result"] or not step["result"]["private"] for step in facts.values()
                   if isinstance(step, dict))
    finally:
        await peer.close()


async def test_after_result_counts_from_the_event_that_published_the_result(bridge):
    """A1–A4."""
    peer = await Device(bridge).start()
    try:
        instance, _ = await directory(bridge)
        async with accepted_work(bridge) as control:
            root = control.current["id"]
            record, operation = await _delegate(bridge, control, instance, key="a1", cwd="/a")
            facts: dict[str, Any] = {}

            async def look(step: str) -> dict[str, Any]:
                view = await tasks(control, {"id": record, "limit": 50}, f"look-{step}")
                facts[step] = {
                    **card_anchor(view["card"]),
                    "timeline": [
                        [e["cursor"], e["kind"]] for e in reversed(view["timeline"]["events"])
                    ],
                    "notices": await notices(bridge, root, record),
                    "record": (await _row(bridge, record))["state"],
                }
                return facts[step]

            result = {"status": "completed", "text": "R"}
            await peer.fact(operation.id, "completed", result)
            published = await look("published")
            await peer.fact(operation.id, "progress", {"text": "late-1"})
            await peer.fact(operation.id, "progress", {"text": "late-2"})
            # A1: the same terminal R re-sent under a new event ID.
            await peer.fact(operation.id, "completed", result)
            replayed = await look("replayed")
            # A2: refused before registration, no event written.
            await set_scope_declared(peer, False)
            refused = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": record, "text": "more"}, "unregistered"
            )
            await settled(bridge)
            facts["unregistered_error"] = refused.error_code
            unregistered = await look("refused_unregistered")
            await set_scope_declared(peer, True)
            # A3, on a second record (no re-sent R to mask its anchor): R, progress, then
            # the connector refuses the resume with its receipt (no event of its own).
            first = record
            record, operation = await _delegate(bridge, control, instance, key="a3", cwd="/b")
            await peer.fact(operation.id, "completed", {"status": "completed", "text": "B"})
            await peer.fact(operation.id, "progress", {"text": "late-b"})
            peer.fail["prompt"] = {"code": "native_refused", "message": "refused"}
            receipt = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": record, "text": "again"}, "receipt"
            )
            await settled(bridge)
            facts["receipt_refusal"] = [receipt.ok, receipt.error_code]
            refused_by_receipt = await look("refused_by_receipt")
        write("after-result", facts, {first: "<record-a>", record: "<record-b>", root: "<root>"})
        progress = [c for c, kind in replayed["timeline"] if kind == "progress"]
        published_at = max(c for c, kind in published["timeline"] if kind == "completed")
        late = [c for c in progress if c > published_at]
        after_published = [c for c, _ in replayed["timeline"] if c > published_at]
        assert len(late) == 2 and published["after_result"]["events"] == 0
        assert facts["unregistered_error"] == "connector_outdated"
        observed = {
            "replayed": replayed["after_result"],
            "replayed_line_has_progress": "之后收到" in replayed["status_line"],
            "unregistered": unregistered["after_result"],
            "receipt_after_result_events": (refused_by_receipt["after_result"] or {}).get(
                "events", 0
            ),
            "receipt_line_has_progress": "之后收到" in refused_by_receipt["status_line"],
            "notices": len(refused_by_receipt["notices"]),
        }
        expected_notices = 1 + (refused_by_receipt["record"] != "completed")
        assert observed == {
            "replayed": {"events": len(after_published), "first_cursor": late[0]},
            "replayed_line_has_progress": True,
            "unregistered": {"events": len(after_published), "first_cursor": late[0]},
            "receipt_after_result_events": 0,
            "receipt_line_has_progress": False,
            "notices": expected_notices,
        }
    finally:
        await peer.close()


async def test_next_cursor_round_trips_and_an_exactly_full_last_page_ends(bridge):
    """P1–P3."""
    validator = JsonSchemaCapabilityValidator()
    assert validator.admit_tools(work_control_tools()) == ()
    peer = await Device(bridge).start()
    try:
        instance, _ = await directory(bridge)
        async with accepted_work(bridge) as control:
            root = control.current["id"]
            record, operation = await _delegate(bridge, control, instance, key="p1", cwd="/p")
            for index in range(3):
                await peer.fact(operation.id, "progress", {"text": f"step-{index}"})
            total = (await tasks(control, {"id": record}, "count"))["card"]["counts"]["events"]
            if total % 2:
                await peer.fact(operation.id, "progress", {"text": "even"})
                total += 1
            limit = total // 2
            everything = await tasks(control, {"id": record, "limit": 50}, "all")
            newest_first = [e["cursor"] for e in everything["timeline"]["events"]]
            pages: list[dict[str, Any]] = []
            args: dict[str, Any] = {"id": record, "limit": limit}
            while len(pages) < 4:
                schema = validator.validate("get_tasks", json.dumps(args))
                page = (await tasks(control, args, f"page-{len(pages)}"))["timeline"]
                pages.append(
                    {
                        "arguments_valid": schema.ok,
                        "events": [e["cursor"] for e in page["events"]],
                        "next_cursor": page["next_cursor"],
                        "next_cursor_type": type(page["next_cursor"]).__name__,
                    }
                )
                if page["next_cursor"] is None:
                    break
                # Fed back exactly as returned.
                args = {"id": record, "limit": limit, "cursor": page["next_cursor"]}
        write(
            "pages",
            {"total": total, "limit": limit, "newest_first": newest_first, "pages": pages},
            {record: "<record>", root: "<root>"},
        )
        assert len(newest_first) == total and newest_first == sorted(newest_first, reverse=True)
        assert {
            "reads": len(pages),
            "all_arguments_valid": all(p["arguments_valid"] for p in pages),
            "cursor_types": [p["next_cursor_type"] for p in pages],
            "events": [c for p in pages for c in p["events"]],
        } == {
            "reads": 2,
            "all_arguments_valid": True,
            "cursor_types": ["str", "NoneType"],
            "events": newest_first,
        }
    finally:
        await peer.close()
