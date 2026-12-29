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
  ``result_ref`` of the record, or learns the private progress from the summary,
  message page or parent listing;
- R3 any reader sees private fields with the result: ``checkpoint``,
  ``checkpoint_revision``, ``checkpoint_status``, ``published_revision``,
  ``result_event``, ``notified_revision``, ``cache_samples``;
- R4 the owner's own tree read changes (control);
- R5 (with d24413b4's no-repeat rule) a first page holding the native event the result
  was settled from (``result: true``) also repeats the result card, or a first page
  without that event (real progress after the result pushed it off) gives no result.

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
  ``worker-result:<id>:<rev>`` notice), or the private ``published_revision`` shows;
- C6 while a later round runs, the earlier round's native event still carries
  ``result: true`` on the first page (the old result passed off as this round's).

After-result anchor (review 3)

- A1 result R, then progress, then R re-sent under a new event ID (the record is not
  settled again, no new notice): ``after_result`` restarts at the re-sent R and
  reports no progress;
- A2 a resume refused before registration writes no event: the anchor and the count
  stay the same (control);
- A3 a resume the connector refuses with a receipt ends the record without any
  completed event of its own: the earlier round's completed becomes its anchor and
  the status line claims progress after this round's result;
- A4 nothing of this wakes the parent (one ``worker-result`` notice per real result);
- A5 a result published without an event of its own (the connector refuses the resume
  with a receipt) while the earlier round's completed is the record's last event: that
  event is marked ``result: true`` and the new result is withheld from the first page.

Released during a later round (review 5)

- L1 A completed and its notice reached the parent; the parent resumed the record, the
  native side took B up and B is still running; the parent then releases the record
  (``manage_task(action=release)``: cancelled/released, settled by the parent with no
  result notice). A comes back as this round's result: the directory lists its
  ``result_ref``, A's event is marked ``result: true`` on the first page, or a first
  page without A's event (B's progress pushed it off) supplies A's success card;
- L2 the released record's card counts ``after_result`` from A, as if B's events
  followed this round's result;
- L3 the release rewrites what happened: A's event leaves the timeline or changes, a
  ``worker-result`` notice is added or removed, the record ends other than
  cancelled/released;
- L4 (control) releasing a record still at its original completed A loses A: no
  marker, no result card off the first page, no ``result_ref``, or a changed notice;
- L5 the ``manage_task`` receipt of a release that left the record at its original
  completed (the writer skips a terminal record) still says ``state: cancelled``;
  the receipt must name the record's stored state (control: releasing the running
  round says cancelled and the record is cancelled);
- L6 the same for ``cancel`` of a completed record (only a failed one is ended by
  cancel): the receipt says cancelled while the record stays completed.

Stopping an observation is the same code path, but an observation only ends as
cancelled (``observed_session_gone``), so its cancelled receipt matches the record.

``after_result`` gives only ``events`` (d24413b4 dropped ``first_cursor``/``last_at``);
which event it counts from is read from the ``result: true`` marker instead.

Timeline pages (review 4)

- P1 ``next_cursor`` is not accepted verbatim by the declared ``get_tasks.cursor``
  (string) schema;
- P2 a last page that is exactly full still returns a ``next_cursor``, costing one
  more read that returns nothing;
- P3 paging skips or repeats an event, or the first page is not the newest.

Artifacts (no Person or Work IDs):
``test-results/external-agent-observability/backend-result-review-<case>.json``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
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

OUT = Path(__file__).resolve().parents[2] / "test-results" / "external-agent-observability"
PRIVATE = frozenset(
    {
        "checkpoint",
        "checkpoint_revision",
        "checkpoint_status",
        "published_revision",
        "result_event",
        "notified_revision",
        "cache_samples",
    }
)


def write(case: str, facts: dict[str, Any], names: dict[str, str]) -> None:
    text = json.dumps(facts, indent=2, ensure_ascii=False, sort_keys=True)
    for identity, label in names.items():
        text = text.replace(identity, label)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"backend-result-review-{case}.json").write_text(text + "\n", encoding="utf-8")


async def tasks(control, args: dict[str, Any], key: str) -> dict[str, Any]:
    outcome = await control.tool_outcome("get_tasks", args, key)
    assert outcome.ok, outcome
    return outcome.data


def result_of(view: dict[str, Any]) -> dict[str, Any] | None:
    result = view.get("result")
    if result is None:
        return None
    return {
        "fields": sorted(result),
        "state": result.get("state"),
        "text": result.get("text"),
        "private": sorted(PRIVATE & set(result)),
    }


def round_result(view: dict[str, Any]) -> dict[str, Any]:
    """This round's result as one page gives it: the texts of the native events marked
    ``result: true`` and the result card beside them."""
    events = view.get("timeline", {}).get("events", [])
    return {
        "marked": [event["payload"].get("text") for event in events if event.get("result")],
        "result": result_of(view),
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
        "after_result": None if after is None else {"events": after["events"]},
    }


async def test_same_person_reads_the_published_result_from_another_conversation(bridge):
    """R1–R5."""
    peer = await Device(bridge).start()
    try:
        instance, _ = await directory(bridge)

        async def read(reader, name: str) -> dict[str, Any]:
            first = await tasks(reader, {"view": "timeline", "id": record}, f"{name}-first")
            # One event per page: the progress after R1 holds it alone.
            pushed = await tasks(
                reader, {"view": "timeline", "id": record, "limit": 1}, f"{name}-pushed"
            )
            detail = await tasks(reader, {"id": record}, f"{name}-summary")
            messages = await tasks(reader, {"id": record, "view": "messages"}, f"{name}-messages")
            listing = await tasks(reader, {"parent": root, "status": "all"}, f"{name}-children")
            child = next(item for item in listing["tasks"] if item["id"] == record)
            return {
                "progress": [
                    [item["text"] for item in view.get("recent_messages", [])]
                    for view in (detail, messages, child)
                ],
                "activity": ["latest_activity" in view for view in (detail, child)],
                "card": "card" in first,
                "timeline": "timeline" in first,
                "first_page": round_result(first),
                "pushed_out": round_result(pushed),
                "result_ref": await ref_of(reader, root, record, f"{name}-ref") is not None,
            }

        async with accepted_work(bridge) as control:
            root = control.current["id"]
            record, operation = await _delegate(bridge, control, instance, key="r1", cwd="/r")
            await peer.fact(
                operation.id,
                "progress",
                {
                    "text": "R1-private-progress",
                    "assistant": {"model": "opus", "request_id": "r1-update"},
                },
            )
            await peer.fact(operation.id, "completed", {"status": "completed", "text": "R1"})
            await peer.fact(operation.id, "progress", {"text": "after R1"})
            reads: dict[str, Any] = {"owner_tree": await read(control, "owner")}
        repository = WorkRepository(bridge.database)
        # qq private: the same Person (10001) in another conversation; telegram 10001
        # unmerged: another Person.
        for name, platform in (("same_person", "qq"), ("other_person", "telegram")):
            event = await _event(bridge.database, await _scope(bridge.database, platform), name)
            observer = await _control(repository, event, name, start=False)
            try:
                reads[name] = await read(observer, name)
            finally:
                await repository.release(observer.lease)
        write("visibility", reads, {record: "<record>", root: "<root>"})
        published = reads["owner_tree"]["pushed_out"]["result"]
        assert published is not None and "R1" in published["text"]
        assert published["state"] == "completed"
        assert published["fields"] == ["child_id", "state", "text"]
        assert published["private"] == []
        allowed = {
            "progress": [["R1-private-progress"]] * 3,
            "activity": [True, True],
            "card": True,
            "timeline": True,
            # R5: the settling event on the page, and the card not repeated beside it.
            "first_page": {"marked": ["R1"], "result": None},
            # R1/R5: with it off the page, the same result card, field for field.
            "pushed_out": {"marked": [], "result": published},
            "result_ref": True,
        }
        assert reads == {
            "owner_tree": allowed,
            "same_person": allowed,
            "other_person": {
                "progress": [[], [], []],
                "activity": [False, False],
                "card": False,
                "timeline": False,
                "first_page": {"marked": [], "result": None},
                "pushed_out": {"marked": [], "result": None},
                "result_ref": False,
            },
        }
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
                view = await tasks(control, {"view": "timeline", "id": record}, f"look-{step}")
                row = await _row(bridge, record)
                facts[step] = {
                    "record": [row["state"], row["reason"]],
                    "card_state": view["card"]["state"],
                    **round_result(view),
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

        def shown(step: str) -> list[Any]:
            # Each first page shows its round's result once: the marked native event
            # (the card is then not repeated) or the card.
            return [facts[step]["marked"], facts[step]["result"], facts[step]["card_state"]]

        r1 = facts["published"]
        assert r1["result_ref"]["revision"] == r1["notices"][-1]
        assert facts["refused_resume"] == "connector_outdated"
        refused_facts = facts["after_refused_resume"]
        observed = {
            "published": shown("published"),
            # C5: the restored record keeps its result at the revision it was published at.
            "refused": shown("after_refused_resume"),
            "refused_ref_revision": (refused_facts["result_ref"] or {}).get("revision"),
            # C1/C2/C6: a running round shows no earlier result as its own.
            "followup_running": [
                *shown("followup_running"),
                facts["followup_running"]["result_ref"],
            ],
            "resume_running": [*shown("resume_running"), facts["resume_running"]["result_ref"]],
            # C4: each published round shows its own result, at its notice revision.
            "followup_published": shown("followup_published"),
            "followup_ref_revision": facts["followup_published"]["result_ref"]["revision"],
            "resume_published": shown("resume_published"),
            "resume_ref_revision": facts["resume_published"]["result_ref"]["revision"],
        }
        assert observed == {
            "published": [["R1"], None, "completed"],
            "refused": [["R1"], None, "completed"],
            "refused_ref_revision": r1["notices"][-1],
            "followup_running": [[], None, "running", None],
            "resume_running": [[], None, "running", None],
            "followup_published": [["T1"], None, "completed"],
            "followup_ref_revision": facts["followup_published"]["notices"][-1],
            "resume_published": [["R2"], None, "completed"],
            "resume_ref_revision": facts["resume_published"]["notices"][-1],
        }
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
                view = await tasks(
                    control, {"view": "timeline", "id": record, "limit": 50}, f"look-{step}"
                )
                events = view["timeline"]["events"]
                facts[step] = {
                    **card_anchor(view["card"]),
                    "timeline": [[e["cursor"], e["kind"]] for e in reversed(events)],
                    "marked_cursors": [e["cursor"] for e in events if e.get("result")],
                    **round_result(view),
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
            # A5, a third record: A3 with no progress, so the earlier round's completed is
            # the last event when the refusal settles the record.
            second = record
            refusal = peer.fail.pop("prompt")
            record, operation = await _delegate(bridge, control, instance, key="a5", cwd="/c")
            await peer.fact(operation.id, "completed", {"status": "completed", "text": "C"})
            peer.fail["prompt"] = refusal
            await control.tool_outcome(
                "manage_task", {"action": "resume", "id": record, "text": "again"}, "receipt-c"
            )
            await settled(bridge)
            no_progress = await look("refused_without_progress")
        write(
            "after-result",
            facts,
            {first: "<record-a>", second: "<record-b>", record: "<record-c>", root: "<root>"},
        )
        progress = [c for c, kind in replayed["timeline"] if kind == "progress"]
        published_at = max(c for c, kind in published["timeline"] if kind == "completed")
        late = [c for c in progress if c > published_at]
        after_published = [c for c, _ in replayed["timeline"] if c > published_at]
        assert len(late) == 2 and published["after_result"]["events"] == 0
        assert facts["unregistered_error"] == "connector_outdated"
        observed = {
            # A1: counted from the event that published R, which alone is marked.
            "published_marked": published["marked_cursors"],
            "replayed": replayed["after_result"],
            "replayed_marked": replayed["marked_cursors"],
            "replayed_line_has_progress": "之后收到" in replayed["status_line"],
            "unregistered": unregistered["after_result"],
            "unregistered_marked": unregistered["marked_cursors"],
            "receipt_after_result_events": (refused_by_receipt["after_result"] or {}).get(
                "events", 0
            ),
            "receipt_line_has_progress": "之后收到" in refused_by_receipt["status_line"],
            "notices": len(refused_by_receipt["notices"]),
            # A5: the refusal's result is this round's; the earlier completed is not.
            "no_progress": [no_progress["record"], no_progress["marked"], no_progress["result"]],
        }
        expected_notices = 1 + (refused_by_receipt["record"] != "completed")
        assert observed == {
            "published_marked": [published_at],
            "replayed": {"events": len(after_published)},
            "replayed_marked": [published_at],
            "replayed_line_has_progress": True,
            "unregistered": {"events": len(after_published)},
            "unregistered_marked": [published_at],
            "receipt_after_result_events": 0,
            "receipt_line_has_progress": False,
            "notices": expected_notices,
            "no_progress": ["failed", [], no_progress["result"]],
        }
        assert no_progress["result"]["state"] == "failed"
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
            everything = await tasks(
                control, {"view": "timeline", "id": record, "limit": 50}, "all"
            )
            newest_first = [e["cursor"] for e in everything["timeline"]["events"]]
            pages: list[dict[str, Any]] = []
            args: dict[str, Any] = {"view": "timeline", "id": record, "limit": limit}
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
                # Old callers feed back the numeric string without an explicit view.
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


async def test_releasing_a_running_round_does_not_bring_back_the_earlier_result(bridge):
    """L1–L4."""
    peer = await Device(bridge).start()
    try:
        instance, _ = await directory(bridge)
        async with accepted_work(bridge) as control:
            root = control.current["id"]

            async def look(record: str, step: str) -> dict[str, Any]:
                first = await tasks(control, {"view": "timeline", "id": record}, f"{step}-first")
                # B's progress (or the control's) is the newest event: A is off this page.
                pushed = await tasks(
                    control, {"view": "timeline", "id": record, "limit": 1}, f"{step}-pushed"
                )
                everything = await tasks(
                    control, {"view": "timeline", "id": record, "limit": 50}, f"{step}-all"
                )
                row = await _row(bridge, record)
                return {
                    "record": [row["state"], row["reason"]],
                    **card_anchor(first["card"]),
                    "first_page": round_result(first),
                    "pushed_out": round_result(pushed),
                    "result_ref": await ref_of(control, root, record, f"{step}-ref"),
                    "timeline": [
                        [e["kind"], (e["payload"] or {}).get("text")]
                        for e in reversed(everything["timeline"]["events"])
                    ],
                    "notices": await notices(bridge, root, record),
                }

            release = {"action": "release"}
            # The released round: A completed, B resumed and running, then released.
            record, operation = await _delegate(bridge, control, instance, key="l1", cwd="/l")
            await peer.fact(operation.id, "completed", {"status": "completed", "text": "A"})
            resumed = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": record, "text": "B"}, "resume"
            )
            await settled(bridge)
            b_op = [c for c in peer.commands if c["action"] == "prompt"][-1]["id"]
            await peer.fact(b_op, "progress", {"text": "B working"})
            before = await look(record, "running")
            released = await control.tool_outcome(
                "manage_task", {**release, "id": record}, "release-running"
            )
            await settled(bridge)
            after = await look(record, "released")
            # L4 control: released while still at its original completed A.
            kept, kept_op = await _delegate(bridge, control, instance, key="l4", cwd="/k")
            await peer.fact(kept_op.id, "completed", {"status": "completed", "text": "K"})
            await peer.fact(kept_op.id, "progress", {"text": "after K"})
            kept_before = await look(kept, "kept")
            kept_release = await control.tool_outcome(
                "manage_task", {**release, "id": kept}, "release-kept"
            )
            await settled(bridge)
            kept_after = await look(kept, "kept-released")
            # L6: cancel of the same completed record.
            kept_cancel = await control.tool_outcome(
                "manage_task", {"action": "cancel", "id": kept}, "cancel-kept"
            )
            await settled(bridge)
            kept_cancelled = (await _row(bridge, kept))["state"]
        facts = {
            "resume_ok": resumed.ok,
            "release_ok": [released.ok, kept_release.ok, kept_cancel.ok],
            # Each tool receipt's status beside the record's stored state after it.
            "receipts": {
                "release_running": [released.data["state"], after["record"][0]],
                "release_completed": [kept_release.data["state"], kept_after["record"][0]],
                "cancel_completed": [kept_cancel.data["state"], kept_cancelled],
            },
            "running": before,
            "released": after,
            "kept_before": kept_before,
            "kept_released": kept_after,
        }
        write(
            "released",
            facts,
            {record: "<record>", kept: "<kept>", root: "<root>", b_op: "<b-op>"},
        )
        assert facts["resume_ok"] and facts["release_ok"] == [True, True, True]
        assert before["record"][0] == "waiting_external" and before["state"] == "running"
        assert before["first_page"] == before["pushed_out"] == {"marked": [], "result": None}
        assert before["result_ref"] is None
        a_notices = before["notices"]
        assert len(a_notices) == 1
        assert {
            # L3: what happened stays; the release only ends the relationship.
            "record": after["record"],
            "timeline": after["timeline"],
            "notices": after["notices"],
            # L1: no earlier result as this round's, on or off the first page.
            "first_page": after["first_page"],
            "pushed_out": after["pushed_out"],
            "result_ref": after["result_ref"],
            # L2
            "after_result": after["after_result"],
        } == {
            "record": ["cancelled", "released"],
            "timeline": before["timeline"],
            "notices": a_notices,
            "first_page": {"marked": [], "result": None},
            "pushed_out": {"marked": [], "result": None},
            "result_ref": None,
            "after_result": None,
        }
        assert ["completed", "A"] in after["timeline"]
        # L4: the original terminal stays the result, marked, carded off-page, listed.
        kept_card = kept_before["pushed_out"]["result"]
        assert kept_card is not None and "K" in kept_card["text"]
        assert {
            key: kept_after[key]
            for key in ("record", "first_page", "pushed_out", "result_ref", "notices", "timeline")
        } == {
            "record": kept_before["record"],
            "first_page": {"marked": ["K"], "result": None},
            "pushed_out": {"marked": [], "result": kept_card},
            "result_ref": kept_before["result_ref"],
            "notices": kept_before["notices"],
            "timeline": kept_before["timeline"],
        }
        assert kept_after["result_ref"]["revision"] == kept_after["notices"][-1]
        # L5/L6: a receipt names the state the record is really in.
        assert facts["receipts"] == {
            "release_running": ["cancelled", "cancelled"],
            "release_completed": ["completed", "completed"],
            "cancel_completed": ["completed", "completed"],
        }
    finally:
        await peer.close()


# I7: an ACP turn broke after none, part or all of its effects. A later
# completion must not rewrite it. The original operation and run are needed to
# attribute any surviving evidence even after the card shows the newest round.
@pytest.mark.parametrize("case", ["empty", "partial", "saved", "unverifiable"])
async def test_lost_result_keeps_the_original_operation_and_evidence(bridge, tmp_path, case):
    from tests.integration.test_acp_lost_turn_e2e import LOST, _acp_scene

    peer, instance, session = await _acp_scene(bridge)
    try:
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            record, original = await _delegate(bridge, control, instance, session)
            artifacts = {"empty": [], "partial": ["a"], "saved": ["a", "b"], "unverifiable": ["a"]}[
                case
            ]
            for name in artifacts:
                (tmp_path / name).write_text(original.id)
                if case != "unverifiable":
                    await peer.event(original.id, "progress", {"text": name})
            await peer.event(original.id, "progress", LOST)
            resumed = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": record, "text": "核对余项"}, "continue"
            )
            assert resumed.ok, resumed
            await settled(bridge)
            first, second = [c["id"] for c in peer.commands if c["action"] == "prompt"]
            assert first == original.id and second != first
            await peer.event(second, "completed", {"status": "completed", "text": "new turn"})
            await peer.event(first, "completed", {"status": "completed", "text": "late"})
            detail = await tasks(control, {"id": record, "view": "timeline"}, "verify")
            view = detail["timeline"]
            before, after = [entry for entry in view["operations"] if entry["action"] == "prompt"]
            witnessed = [
                event["payload"]["text"]
                for event in view["events"]
                if event["operation_id"] == first
                and event["kind"] == "progress"
                and "text" in event["payload"]
                and (tmp_path / event["payload"]["text"]).read_text() == first
            ]
            write(
                "lost-" + case,
                {
                    "prior_status": before["status"],
                    "reason": before.get("reason"),
                    "same_run": before.get("run_id") == original.run_id,
                    "same_parent": before.get("parent_work_id") == parent,
                    "next_status": after["status"],
                    "prompts": 2,
                    "real_files": artifacts,
                    "evidenced_files": witnessed,
                    "published": await notices(bridge, parent, record),
                },
                {},
            )
            assert before["status"] == "unknown" and before["pending"] is False
            assert after["status"] == "completed"
            assert len(await notices(bridge, parent, record)) == 1
            assert [e["operation_id"] for e in view["events"] if e.get("result")] == [second]
            assert sorted(witnessed) == ([] if case == "unverifiable" else artifacts)
            assert before.get("run_id") == original.run_id and original.run_id
            assert before.get("parent_work_id") == parent and before.get("reason") == LOST["reason"]
    finally:
        await peer.close()


# I9: a new delegation and a subsequent read should show the available inputs
# before the first refusal. A changed declaration or a real ending wins over
# that snapshot. Original-operation controls are decided at the endpoint.
@pytest.mark.parametrize(
    "declared", ["queue", "steer", "both", "neither", "changed", "ended", "observe"]
)
async def test_model_can_distinguish_native_input_modes(bridge, declared):
    peer = Device(bridge)
    selected = {"queue": {"queue"}, "steer": {"steer"}, "neither": set()}.get(
        declared, {"queue", "steer"}
    )
    peer.capabilities = [
        c for c in peer.capabilities if c not in {"queue", "steer"} or c in selected
    ]
    await peer.start()
    try:
        instance, session = await directory(bridge)
        async with accepted_work(bridge) as control:
            root = control.current["id"]
            observe = declared == "observe"
            args = {"goal": "核对产物", "executor": {"agent": instance}, "session": session}
            if observe:
                args["relationship"] = "observe"
            start = await control.tool_outcome("start_subtask", args, "begin")
            assert start.ok, start
            await settled(bridge)
            record = start.data["id"]
            detail = await tasks(control, {"id": record}, "look")
            first = start.data.get("capabilities")
            card = detail["card"]
            initial = set(card["executor"]["capabilities"])
            assert initial.intersection({"queue", "steer"}) == selected
            if declared == "changed":
                peer.capabilities.remove("queue")
                peer.catalog_ready.clear()
                await peer.catalog()
                await asyncio.wait_for(peer.catalog_ready.wait(), 5)
            if declared == "ended":
                prompt = next(item for item in peer.commands if item["action"] == "prompt")
                await peer.fact(prompt["id"], "completed", {"status": "completed", "text": "one"})
            before = len(peer.commands)
            mode = "steer" if declared == "steer" else "queue"
            call = await control.tool_outcome(
                "message_task", {"id": record, "text": "追补一项", "mode": mode}, "addition"
            )
            await settled(bridge)
            actions = [command["action"] for command in peer.commands[before:]]
            reread = (await tasks(control, {"id": record}, "again"))["card"]
            write(
                "modes-" + declared,
                {
                    "first": first,
                    "detail": sorted(initial),
                    "mode": mode,
                    "refusal": call.error_code,
                    "actions": actions,
                    "after": reread["executor"]["capabilities"],
                    "resume": reread.get("can_resume"),
                },
                {},
            )
            if declared in {"changed", "neither", "observe", "ended"}:
                assert not actions and not call.ok
                assert call.error_code == {
                    "ended": "delegation_finished_use_resume",
                    "observe": "observe_only",
                }.get(declared, "unsupported_action")
            else:
                assert call.ok and actions == [mode]
            assert first and set(first) == initial
            assert detail.get("parent") == (None if observe else root)
            assert reread["can_resume"] == (declared == "ended")
            if declared == "changed":
                assert "queue" not in reread["executor"]["capabilities"]
    finally:
        await peer.close()


# A changed catalog can preserve prompt while dropping the delegation's model
# or scope. Querying and resuming must agree without stripping either choice.
@pytest.mark.parametrize("lost", ["model", "model_all", "scope"])
async def test_resume_uses_the_original_requirements_in_the_live_catalog(bridge, lost):
    peer = Device(bridge)
    peer.capabilities.extend(["model", "model_all"])
    await peer.start()
    try:
        instance, _ = await directory(bridge)
        async with accepted_work(bridge) as control:
            args = {
                "goal": "保留模型与范围",
                "executor": {
                    "agent": instance,
                    "model": "custom",
                    "model_scope": "main" if lost != "model_all" else "all",
                },
                "cwd": "/work",
            }
            start = await control.tool_outcome("start_subtask", args, "begin")
            assert start.ok, start
            await settled(bridge)
            record = start.data["id"]
            prompt = next(item for item in peer.commands if item["action"] == "prompt")
            await peer.fact(prompt["id"], "completed", {"status": "completed", "text": "ready"})
            first = (await tasks(control, {"id": record}, "before"))["card"]
            peer.capabilities.remove(lost)
            peer.catalog_ready.clear()
            await peer.catalog()
            await asyncio.wait_for(peer.catalog_ready.wait(), 5)
            after = (await tasks(control, {"id": record}, "after"))["card"]
            call = await control.tool_outcome(
                "manage_task", {"id": record, "action": "resume", "text": "继续"}, "resume"
            )
            write(
                "dropped-" + lost,
                {
                    "before": first.get("can_resume"),
                    "after": after.get("can_resume"),
                    "error": call.error_code,
                },
                {},
            )
            assert (
                not call.ok
                and call.error_code
                == {
                    "model": "model_unsupported",
                    "model_all": "model_scope_unsupported",
                    "scope": "connector_outdated",
                }[lost]
            )
            assert sum(c["action"] == "prompt" for c in peer.commands) == 1
            assert first["can_resume"] and not after["can_resume"]
    finally:
        await peer.close()
