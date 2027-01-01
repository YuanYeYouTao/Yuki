"""Typed execution evidence, separate from lossy model-facing tool text."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

from yuki.capabilities.results import ToolExecutionResult, process_receipt


@dataclass(slots=True)
class ResultCapture:
    work_id: str
    effect_key: str
    outcome: ToolExecutionResult | None = None
    artifact_handle: str | None = None
    evidence: dict[str, Any] | None = None
    source_event_ids: tuple[int, ...] = ()
    source_privacy_generation: int | None = None

    def observe_sources(self, event_ids: tuple[int, ...], privacy: int | None) -> None:
        """Retain the original read dependencies across the calls this capture records."""
        self.source_event_ids = tuple(dict.fromkeys((*self.source_event_ids, *event_ids)))
        if event_ids and privacy is not None:
            self.source_privacy_generation = (
                privacy
                if self.source_privacy_generation is None
                else min(privacy, self.source_privacy_generation)
            )


current_result_capture: ContextVar[ResultCapture | None] = ContextVar(
    "work_result_capture", default=None
)

# Read-only: a tool name kept in original durable records -> the current tool
# whose receipt semantics it shares. Only readers of original receipts and
# history consult it; a new call never resolves through it, and records keep
# their original name. Retired names without a successor (local_device,
# run_python, environment_service, get_my_capabilities, time_get_current) are
# not aliases and keep their own reading. A split tool maps to the successor
# carrying its action semantics; readers still branch on the original action.
RECORDED_TOOL_NAMES: Mapping[str, str] = MappingProxyType(
    {
        "send_message": "send",
        "web_read": "read_webpage",
        "recall_own_message": "recall_message",
        "query_chat_history": "read_chat",
        "find_conversations": "find_contacts",
        "get_group_members": "get_members",
        "read_memory": "search_memory",
        "memory_change": "edit_memory",
        "update_short_state": "set_short_note",
        "workspace_inspect": "view_file",
        "inspect_conversation_attachment": "view_file",
        "save_conversation_attachment_to_workspace": "copy_file",
        "read_tool_artifact": "read_result",
        "terminal_exec": "run_command",
        "terminal_read": "read_command",
        "terminal_control": "control_command",
        "environment_status": "get_environment",
        "task_control": "manage_task",
        "subagent_start": "start_subtask",
        "subagent_control": "message_task",
        "automation_query": "get_schedules",
        "automation_manage": "manage_schedule",
        "external_agent": "use_coding_agent",
    }
)


def recorded_tool(name: str) -> str:
    """The current tool whose semantics an originally recorded name carries."""
    return RECORDED_TOOL_NAMES.get(name, name)


def execution_finished(evidence: dict[str, Any]) -> bool:
    """Only an explicit terminal receipt can settle the original owned relation.

    A successful read can observe a failed process. Conversely, a failed read
    with no status says nothing about whether that process has finished.
    Detached ends delegation or supervision; native_pending remains the separate
    last observation of the native execution, not proof that it has finished.
    """
    status = evidence.get("operation_status", evidence.get("status"))
    return (
        isinstance(status, str)
        and status in {"completed", "succeeded", "failed", "cancelled", "detached"}
        and not evidence.get("pending")
        and not evidence.get("uncertain")
    )


def execution_evidence(  # noqa: C901, PLR0912
    outcome: ToolExecutionResult,
    *,
    tool: str,
    side_effecting: bool,
    arguments: str = "{}",
) -> dict[str, Any]:
    """Project execution facts before any presentation truncation occurs."""
    value = outcome.data
    body = value if isinstance(value, dict) else {}
    if isinstance(body.get("progress"), dict):
        body = body["progress"]
    # The evidence keeps the original name; only its reading follows the map.
    reading = recorded_tool(tool)
    artifacts: list[str] = []
    observed_event_ids: list[int] = []

    # Typed external payloads can be deep or reuse containers. Walk iteratively
    # so presentation failures cannot also break the durable receipt projection.
    stack, seen = [body], set()
    while stack:
        item = stack.pop()
        if isinstance(item, (dict, list, tuple)):
            if id(item) in seen:
                continue
            seen.add(id(item))
            if isinstance(item, dict):
                if isinstance(item.get("artifact_id"), str):
                    artifacts.append(item["artifact_id"])
                if (
                    reading in {"send", "interact"}
                    and item.get("status") == "succeeded"
                    and type(item.get("event_id")) is int
                ):
                    observed_event_ids.append(item["event_id"])
                stack.extend(reversed(tuple(item.values())))
            else:
                stack.extend(reversed(item))
    try:
        args = json.loads(arguments)
    except ValueError:
        # Live calls pass the model's raw argument text. Text that is not JSON was refused
        # before dispatch, and that refusal still records its evidence here.
        args = {}
    # local_device is retained only to interpret its original durable receipts.
    if reading == "get_coding_agents" or (
        reading in {"use_coding_agent", "local_device"}
        and isinstance(args, dict)
        and args.get("action") in {"list", "get"}
    ):
        side_effecting = False
    control: dict[str, Any] | None = None
    if reading == "use_coding_agent" and isinstance(args, dict):
        # ``respond`` is the original recorded action of today's ``answer``.
        control = (
            body.get("permission_response", body)
            if args.get("action") in {"respond", "answer"}
            else body.get("close")
            if args.get("action") == "close"
            else body
            if args.get("action") in {"cancel", "detach", "steer", "respond", "answer", "watch"}
            else None
        )
    admitted = isinstance(control, dict) and (
        control.get("admitted") is True or control.get("cancel_requested") is True
    )
    effect_body = control if isinstance(control, dict) else body
    delivered: list[str] = []
    caption_delivered = False
    delivered_message = False
    if reading == "send" and isinstance(args, dict):
        parts = body.get("parts")
        steps = (
            parts
            if isinstance(parts, list)
            else [body["file"], body["caption"]]
            if isinstance(body.get("file"), dict) and isinstance(body.get("caption"), dict)
            else [body]
        )
        delivered = list(
            dict.fromkeys(
                step["artifact_id"]
                for step in steps
                if isinstance(step, dict)
                and isinstance(step.get("artifact_id"), str)
                and step.get("status") == "succeeded"
            )
        )
        artifacts.extend(delivered)
        text_steps = [
            step
            for step in steps
            if isinstance(step, dict)
            and (
                step.get("text_planned") is True
                or (
                    step.get("delivered_text_available") is True
                    and bool(step.get("delivered_text"))
                )
            )
        ]
        caption_delivered = bool(text_steps) and all(
            step.get("status") == "succeeded" and step.get("delivered_text_available") is True
            for step in text_steps
        )
        if tool == "send_message":
            # Read historical evidence in its original shape; never an executable alias.
            original_file = body.get("file", body)
            if (
                isinstance(args.get("artifact_id"), str)
                and isinstance(original_file, dict)
                and original_file.get("status") == "succeeded"
                and args["artifact_id"] not in delivered
            ):
                delivered.append(args["artifact_id"])
                artifacts.append(args["artifact_id"])
            if not text_steps:
                original_caption = body.get("caption")
                caption_delivered = bool(
                    (
                        isinstance(original_caption, dict)
                        and original_caption.get("status") == "succeeded"
                    )
                    or (
                        args.get("attachment_kind") == "image" and body.get("status") == "succeeded"
                    )
                )
        delivered_message = bool(
            isinstance(args.get("text"), str)
            and args["text"].strip()
            and (
                body.get("status") == "succeeded"
                if tool == "send_message" and not args.get("attachment_kind")
                else caption_delivered
            )
        )
    raw_status = "admitted" if admitted else effect_body.get("status")
    status = raw_status if isinstance(raw_status, str) else None
    process = process_receipt(outcome)
    return {
        "tool": tool,
        **(
            {"target_revision": body["target_revision"]}
            if outcome.provider_id == "work_control" and "target_revision" in body
            else {}
        ),
        **(
            {"end_turn": True}
            if tool == "send"
            and isinstance(args, dict)
            and args.get("end_turn") is True
            and outcome.ok
            and status == "succeeded"
            else {}
        ),
        **(
            {"action": args.get("action")}
            if reading in {"use_coding_agent", "get_coding_agents", "local_device"}
            and isinstance(args, dict)
            else {}
        ),
        "side_effecting": side_effecting,
        "artifacts": list(dict.fromkeys(artifacts)),
        "delivered_artifacts": delivered,
        "caption_delivered": caption_delivered,
        "delivered_message": delivered_message,
        "delivery_target": body.get("target") if delivered or delivered_message else None,
        "run_id": body.get("run_id"),
        **{
            name: body[name]
            for name in ("operation_id", "device_id", "instance_id", "session_id", "execution_id")
            if isinstance(body.get(name), str)
        },
        **{
            name: body[name]
            for name in ("operation_status", "native_status", "native_pending")
            if name in body
        },
        **({"request_id": body["request_id"]} if isinstance(body.get("request_id"), str) else {}),
        **(
            {"resource_request_id": body["resource_request_id"]}
            if isinstance(body.get("resource_request_id"), str)
            else {}
        ),
        "ok": admitted
        or (
            outcome.ok
            and not effect_body.get("error")
            and process.get("succeeded") is not False
            and status not in {"failed", "cancelled", "uncertain", "unknown"}
            and effect_body.get("exit_code") in (None, 0)
        ),
        "pending": not admitted
        and (bool(effect_body.get("pending")) or status in {"running", "queued", "waiting"}),
        "uncertain": not admitted
        and (
            outcome.uncertain
            or bool(effect_body.get("uncertain"))
            or status in {"uncertain", "unknown"}
        ),
        "status": status,
        "error_code": outcome.error_code,
        "retryable": outcome.retryable,
        "mutation_committed": True if admitted else outcome.mutation_committed,
        **(
            {"request_postcondition_satisfied": True}
            if outcome.ok
            and not outcome.uncertain
            and outcome.request_postcondition_satisfied is True
            else {}
        ),
        "executed": body.get("executed", True),
        **(
            {
                "source_event_ids": list(outcome.source_event_ids),
                "source_privacy_generation": outcome.source_privacy_generation,
            }
            if outcome.source_event_ids
            else {}
        ),
        **(
            {"observed_event_ids": list(dict.fromkeys(observed_event_ids))}
            if observed_event_ids
            else {}
        ),
        **({"process": process} if process else {}),
    }


def readonly_call_signature(name: str, arguments: str) -> str:
    """Canonical readonly reuse signature; argument key order is not identity."""
    try:
        value = json.loads(arguments)
    except ValueError:
        normalized = arguments.strip()
    else:
        normalized = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(json.dumps([name, normalized], ensure_ascii=False).encode()).hexdigest()


def effect_evidence(
    outcome: ToolExecutionResult,
    *,
    tool: str,
    side_effecting: bool,
    arguments: str,
) -> dict[str, Any]:
    """Durable receipt evidence: typed facts plus the readonly signature."""
    evidence = execution_evidence(
        outcome, tool=tool, side_effecting=side_effecting, arguments=arguments
    )
    if not side_effecting:
        evidence["readonly_call_signature"] = readonly_call_signature(tool, arguments)
    return evidence


def captured_evidence(
    capture: ResultCapture, *, tool: str, side_effecting: bool, arguments: str
) -> dict[str, Any] | None:
    """Recorded evidence wins; otherwise project the typed outcome; None if neither."""
    if capture.evidence is not None:
        return capture.evidence
    if capture.outcome is None:
        return None
    return execution_evidence(
        capture.outcome, tool=tool, side_effecting=side_effecting, arguments=arguments
    )


def historical_evidence(  # noqa: C901, PLR0912
    receipt: dict[str, Any],
    *,
    state: str = "accepted",
    original_tool: str = "legacy_tool",
    kind: str = "tool",
) -> dict[str, Any]:
    """Read original facts without promoting absent or malformed display data."""
    from yuki.capabilities.results import normalize_legacy_result

    invocation = receipt.get("invocation", {})
    if isinstance(invocation, dict) and isinstance(invocation.get("tool_id"), str):
        original_tool = invocation["tool_id"]

    # Final transport receipts predate and intentionally do not use tool outcomes.
    # Only their exact domain/state proof can settle them; a tool row never gets this exemption.
    if kind == "final" and not any(key in receipt for key in ("outcome", "result", "status", "ok")):
        accepted = (
            state == "accepted"
            and receipt.get("transport_accepted") is True
            and "error" not in receipt
            and all(
                receipt.get(key, expected) is expected
                for key, expected in (
                    ("pending", False),
                    ("uncertain", False),
                    ("executed", True),
                    ("mutation_committed", True),
                )
            )
        )
        refused = (
            state == "failed"
            and receipt.get("error") == "delivery_not_dispatched"
            and receipt.get("executed") is False
            and receipt.get("mutation_committed") is False
            and "transport_accepted" not in receipt
            and receipt.get("pending", False) is False
            and receipt.get("uncertain", False) is False
        )
        if accepted or refused:
            return {
                "tool": "final_delivery",
                "side_effecting": True,
                "ok": accepted,
                "executed": accepted,
                "mutation_committed": accepted,
                "pending": False,
                "uncertain": False,
                "status": "succeeded" if accepted else "not_dispatched",
                "transport_accepted": accepted,
                "error_code": None if accepted else "delivery_not_dispatched",
            }

    evidence = receipt.get("outcome")
    valid = isinstance(evidence, dict) and (
        type(evidence.get("ok")) is bool
        or evidence.get("pending") is True
        or evidence.get("uncertain") is True
        or evidence.get("side_effecting") is False
    )
    if isinstance(evidence, dict):
        for key in ("ok", "pending", "uncertain", "side_effecting", "executed", "retryable"):
            if key in evidence and type(evidence[key]) is not bool:
                valid = False
        if evidence.get("status") is not None and not isinstance(evidence["status"], str):
            valid = False
        if (
            "mutation_committed" in evidence
            and evidence["mutation_committed"] is not None
            and type(evidence["mutation_committed"]) is not bool
        ):
            valid = False
    if valid and isinstance(evidence, dict):
        result = dict(evidence)
    elif evidence is None or evidence == {}:
        payload = receipt.get("result")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = None
        try:
            if (
                not isinstance(payload, dict)
                or type(payload.get("ok")) is not bool
                or payload.get("truncated") is True
            ):
                raise ValueError("historical_outcome_unknown")
            body = payload.get("data", payload)
            if not isinstance(body, dict):
                body = payload
            original_body = body
            if isinstance(body, dict) and isinstance(body.get("progress"), dict):
                body = body["progress"]
            if isinstance(body, dict):
                if body.get("status") is not None and not isinstance(body["status"], str):
                    raise ValueError("historical_outcome_unknown")
                if body.get("truncated") is True or any(
                    key in body and type(body[key]) is not bool
                    for key in ("pending", "uncertain", "executed")
                ):
                    raise ValueError("historical_outcome_unknown")
            result = execution_evidence(
                replace(
                    normalize_legacy_result(
                        payload, provider_id="historical", tool_name=original_tool
                    ),
                    data=original_body,
                ),
                tool=original_tool,
                side_effecting=True,
                arguments=json.dumps({"action": invocation.get("action")})
                if isinstance(invocation, dict)
                else "{}",
            )
        except (TypeError, ValueError):
            result = {"ok": False, "uncertain": True, "side_effecting": True, "executed": True}
    else:
        # Retain original identifiers and explicit pending facts for reconciliation.
        result = dict(evidence) if isinstance(evidence, dict) else {}
        result.update(ok=False, uncertain=True, side_effecting=True, executed=True)
        if result.get("status") is not None and not isinstance(result["status"], str):
            result.pop("status")
    if result.get("status") in {"unknown", "uncertain"}:
        result.update(ok=False, uncertain=True)
    elif result.get("status") in {"running", "queued", "waiting"}:
        result["pending"] = True
    if (
        isinstance(invocation, dict)
        and isinstance(invocation.get("tool_id"), str)
        and recorded_tool(invocation["tool_id"]) == "use_coding_agent"
    ):
        result["tool"] = invocation["tool_id"]
        if "action" in invocation:
            result.setdefault("action", invocation["action"])
    if state in {"prepared", "unknown"} and result.get("side_effecting") is not False:
        result["uncertain"] = True
    return result
