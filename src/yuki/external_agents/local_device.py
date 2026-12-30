"""Personal-device terminals and byte transfer over the original Connector connection."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import func, select, update

from yuki.client_api.db_models import ClientDeviceModel
from yuki.client_api.errors import ClientError
from yuki.external_agents.computer_sharing import FETCH_FILES, RECEIVE_FILES, ComputerGrants
from yuki.external_agents.transport import DeviceOffline
from yuki.identity.credentials import require_person
from yuki.identity.person_identity import person_family_condition, same_person_id
from yuki.sandbox.db_models import SandboxTaskRunModel
from yuki.sandbox.task_repository import LOCAL_PROCESS_MISSING, canonical_json, legacy_local_cleanup
from yuki.workspace.store import WorkspaceError

if TYPE_CHECKING:
    from yuki.external_agents.service import ExternalAgentService
    from yuki.external_agents.transport import DeviceConnection


FIRST_RESULT_SECONDS = 4.5
# What the exec answer itself established; the first read reports later facts only.
ADMISSION = ("run_id", "request_id", "admitted", "shell", "cwd")


def terminal_target(row: SandboxTaskRunModel) -> dict[str, Any] | None:
    return cast(dict[str, Any] | None, json.loads(row.source_json).get("terminal_target"))


def _terminal_receipt(row: SandboxTaskRunModel) -> dict[str, Any]:
    result: dict[str, Any] = json.loads(row.completion_json or row.progress_json)
    if legacy_local_cleanup(result):
        return {**result, "status": "unknown", "uncertain": True}
    return result


class LocalDeviceService:
    def __init__(self, agents: ExternalAgentService) -> None:
        self.agents = agents
        self.database = agents.database
        self.tasks = agents.tasks

    async def authorize(self, device_id: str, actor: str) -> None:
        async with self.database.read_session() as reader:
            principal = await self.agents.identity.require_device(reader, device_id)
            await require_person(reader, actor)
            if not await same_person_id(reader, principal.source_person_id, actor):
                raise ClientError("not_found")

    async def connection(self, device_id: str, actor: str) -> DeviceConnection:
        await self.authorize(device_id, actor)
        return self.agents.connections.get(device_id)

    async def granted(
        self, grant_id: str, actor: str, ability: str, *, closing: bool = False
    ) -> DeviceConnection:
        """The computer of someone who lets this Person exchange files with it."""
        grants = ComputerGrants(self.agents)
        connection = self.agents.connections.get(
            await grants.device(grant_id, actor, RECEIVE_FILES, closing=closing)
        )
        if not connection.device_capabilities.get(ability):
            raise WorkspaceError("connector_outdated")
        return connection

    @staticmethod
    def actor(source: dict[str, Any] | None) -> str:
        # SELF carries no Person (``""``): it has no device of its own.
        actor = None if source is None else source.get("actor_person_id")
        if not isinstance(actor, str) or not actor:
            raise ValueError("local_device_person_source_required")
        return actor

    async def status(self, device_id: str, actor: str) -> dict[str, Any]:
        connection = await self.connection(device_id, actor)
        result = await connection.request(
            {
                "type": "command",
                "resource": "terminal",
                "action": "status",
                "id": f"device-status:{uuid4()}",
                "arguments": {},
            }
        )
        # Status replaces its own fields. The connector version comes from hello/catalog.
        capabilities = connection.device_capabilities.copy()
        for key in (
            "full_access",
            "platform",
            "shell",
            "tty",
            "interrupt_supported",
            RECEIVE_FILES,
            FETCH_FILES,
            "computer",
        ):
            if key in result:
                capabilities[key] = result[key]
            else:
                capabilities.pop(key, None)
        connection.device_capabilities = capabilities
        return {"device_id": device_id, **result}

    async def screen_action(  # noqa: C901
        self,
        tool: str,
        args: dict[str, Any],
        *,
        request_id: str,
        source: dict[str, Any],
        max_dimension: int,
        max_pixels: int,
    ) -> dict[str, Any]:
        """``computer``/``browser`` with ``device``: one Connector command keyed by the call.

        The Connector journals an input before it runs it, so a retry of the call key
        returns the original receipt and an interrupted one is ``unknown``; reads are
        simply read again. The screenshot comes back through the file download loop.
        """
        from yuki.sandbox.environment_tools import READ_ACTIONS, computer_features

        actor = self.actor(source)
        device_id = str(args["device"])
        read = args["action"] in READ_ACTIONS[tool]
        try:
            # Only the existing rule: the device belongs to the person asking.
            connection = await self.connection(device_id, actor)
        except DeviceOffline:
            return {"error": "device_offline", "message": "这台电脑不在线，动作没有执行。"}
        screen = connection.device_capabilities.get("computer")
        if tool == "computer" and isinstance(screen, dict):
            # An older Connector would silently ignore what it does not know (scale,
            # modifiers, element): the call is refused here and never sent (§6.10).
            missing = computer_features(args) - set(screen.get("features") or ())
            if missing:
                return {
                    "error": "device_not_supported",
                    "cause": "connector_outdated",
                    "message": "这台电脑的连接器版本过旧，不支持本次用到的 "
                    + "、".join(sorted(missing))
                    + "，动作没有执行；请本人在 Yuki 桌面端「設定 › 這台電腦」点"
                    "「更新連接器，保留原資料」，或改用旧版支持的动作和参数。",
                }
        command = {
            "type": "command",
            "resource": tool,
            "action": args["action"],
            "id": request_id,
            "arguments": {
                **{key: value for key, value in args.items() if key not in {"device", "action"}},
                "owner": source.get("work_id"),
                # The Connector produces the final image size; the Host never rescales it.
                "max_dimension": max_dimension,
                "max_pixels": max_pixels,
            },
        }
        try:
            result = dict(await connection.request(command))
        except (DeviceOffline, OSError):
            return {
                "error": "device_offline",
                "message": "这台电脑在动作期间断开；"
                + ("先截图确认，不要重复输入。" if not read else "重新连接后再看。"),
                **({} if read else {"status": "unknown"}),
            }
        refused = result.get("error")
        if isinstance(refused, dict):
            # Refused before it ran (old Connector, full access off, invalid command).
            if refused.get("code") == "invalid_resource":
                return {
                    "error": "device_not_supported",
                    "cause": "connector_outdated",
                    "message": "这台电脑的连接器版本过旧，不能操作屏幕或浏览器；"
                    "请本人更新 Yuki 桌面端。",
                }
            return {"error": str(refused.get("code")), "message": str(refused.get("message", ""))}
        status = result.pop("status", None)
        for key in ("state_sequence", "admitted", "pending", "reason", "error_type", "details"):
            result.pop(key, None)
        if status == "unknown" and not result.get("error"):
            # Dispatched, then the Connector stopped before recording a result.
            return {
                "error": "action_unknown",
                "message": "动作可能已经执行，结果未知；先截图或读快照确认，不要重复输入。",
                "status": "unknown",
            }
        if status == "unknown":
            result["status"] = "unknown"
        image = result.pop("image", None)
        if isinstance(image, dict) and not result.get("error"):
            try:
                async with self.download(
                    device_id, actor, image["path"], request_id=f"{request_id}:image"
                ) as (local, _):
                    data = await asyncio.to_thread(local.read_bytes)
                result["image"] = {
                    "base64": base64.b64encode(data).decode("ascii"),
                    "media_type": image["media_type"],
                    "width": image["width"],
                    "height": image["height"],
                }
            except (WorkspaceError, DeviceOffline, OSError) as error:
                # The effect stays a fact; only its picture is missing (a retry of an
                # input returns the original receipt, whose capture was already read).
                result["media_error"] = str(error) or type(error).__name__
        return result

    async def original_run(self, run_id: str, actor: str) -> SandboxTaskRunModel:
        row = await self.tasks.by_run(run_id)
        target = terminal_target(row) if row is not None else None
        if row is None or target is None:
            raise ClientError("not_found")
        await self.authorize_run(row, actor)
        return row

    async def authorize_run(self, row: SandboxTaskRunModel, actor: str) -> None:
        source = json.loads(row.source_json)
        async with self.database.read_session() as reader:
            await require_person(reader, actor)
            device = await reader.get(ClientDeviceModel, source["terminal_target"]["device_id"])
            if (
                device is None
                or device.purpose != "connector"
                or not await same_person_id(reader, device.person_id, actor)
                or not await same_person_id(reader, source["actor_person_id"], actor)
            ):
                raise ClientError("not_found")

    async def _record(self, row: SandboxTaskRunModel, result: dict[str, Any]) -> None:
        completion = result.get("completion")
        if isinstance(completion, dict):
            if row.completion_json == canonical_json(completion, limit=240000):
                return
            await self.tasks.receive(
                {"request_id": row.request_id, "run_id": row.run_id, "result": completion}
            )
            return
        # A later status does not replace cleanup or the choice made at the start.
        previous = json.loads(row.progress_json)
        if "cleanup" in previous:
            return
        chosen = {key: value for key, value in previous.items() if key == "terminal_on_finish"}
        encoded = json.dumps({**result, **chosen}, ensure_ascii=False, sort_keys=True)
        if row.status == "completed" or row.progress_json == encoded:
            return
        async with self.database.immediate_session() as writer:
            await writer.execute(
                update(SandboxTaskRunModel)
                .where(
                    SandboxTaskRunModel.request_id == row.request_id,
                    SandboxTaskRunModel.status == "waiting",
                    SandboxTaskRunModel.progress_json != encoded,
                    func.json_extract(SandboxTaskRunModel.progress_json, "$.cleanup").is_(None),
                )
                .values(progress_json=encoded, updated_at=datetime.now(UTC))
            )

    @staticmethod
    def unknown(row: SandboxTaskRunModel, reason: str) -> dict[str, Any]:
        return {
            "request_id": row.request_id,
            "run_id": row.run_id,
            "status": "unknown",
            "pending": True,
            "uncertain": True,
            "error": reason,
            "retryable": False,
        }

    @classmethod
    def unavailable(cls, row: SandboxTaskRunModel, reason: str) -> dict[str, Any]:
        if row.status == "completed":
            target = terminal_target(row)
            assert target is not None
            return {
                **_terminal_receipt(row),
                "request_id": row.request_id,
                "device_id": target["device_id"],
                "output_unavailable": True,
                "observation_error": reason,
            }
        return cls.unknown(row, reason)

    async def execute(  # noqa: C901, PLR0912
        self,
        name: str,
        args: dict[str, Any],
        *,
        request_id: str,
        source: dict[str, Any] | None,
    ) -> dict[str, Any]:
        actor = self.actor(source)
        command: dict[str, Any]
        if name == "environment_status":
            try:
                return await self.status(args["device_id"], actor)
            except (DeviceOffline, OSError):
                return {"device_id": args["device_id"], "online": False, "error": "device_offline"}
        if name == "terminal_exec":
            device_id = str(args["device_id"])
            await self.authorize(device_id, actor)
            target = {"device_id": device_id, "command": args["command"], "cwd": args.get("cwd")}
            run_id = str(uuid5(NAMESPACE_URL, f"yuki:local-terminal:{request_id}"))
            # ``name`` is the Manager RPC method; the original row payload keeps it.
            row, created = await self.tasks.prepare_once(
                request_id,
                {"tool": name, "arguments": args},
                {**cast(dict[str, Any], source), "terminal_target": target},
                run_id=run_id,
            )
            if row.status == "completed":
                return _terminal_receipt(row)
            command = (
                {
                    "type": "command",
                    "resource": "terminal",
                    "action": "get",
                    "id": f"terminal-reconcile:{uuid4()}",
                    "run_id": run_id,
                    "arguments": {"operation_id": request_id},
                }
                if not created
                else {
                    "type": "command",
                    "resource": "terminal",
                    "action": "exec",
                    "id": request_id,
                    "run_id": run_id,
                    # The Host owns the first observation and Work settlement.
                    "arguments": {
                        key: value
                        for key, value in args.items()
                        if key not in {"device_id", "on_finish", "wait_for_result"}
                    },
                }
            )
        else:
            candidate = (
                await self.tasks.get(str(args["request_id"]))
                if name == "get_code_run_by_request"
                else await self.tasks.by_run(str(args["run_id"]))
            )
            original_target = terminal_target(candidate) if candidate is not None else None
            if candidate is None or original_target is None:
                raise ClientError("not_found")
            row = candidate
            target = original_target
            await self.authorize_run(row, actor)
            if name != "terminal_control" and row.completion_json is not None:
                completion = json.loads(row.completion_json)
                if completion.get("executed") is False:
                    # A refusal has no device-side process or output to look up.
                    return {
                        **completion,
                        "request_id": row.request_id,
                        "device_id": target["device_id"],
                    }
            try:
                await self.authorize(target["device_id"], actor)
            except ClientError as authorization_error:
                if name == "terminal_control" or authorization_error.code != "unauthenticated":
                    raise
                await self.authorize_run(row, actor)
                return self.unavailable(row, "device_authorization_ended")
            if name == "terminal_control":
                command = {
                    "type": "command",
                    "resource": "terminal",
                    "action": args["action"],
                    "id": request_id,
                    "run_id": row.run_id,
                    "arguments": {"text": args.get("text", "")},
                }
            elif name == "get_code_run_by_request":
                command = {
                    "type": "command",
                    "resource": "terminal",
                    "action": "get",
                    "id": request_id,
                    "run_id": row.run_id,
                    "arguments": {"operation_id": row.request_id},
                }
            else:
                command = {
                    "type": "command",
                    "resource": "terminal",
                    "action": "read",
                    "id": request_id,
                    "run_id": row.run_id,
                    "arguments": {
                        key: args[key] for key in ("cursor", "wait_seconds") if key in args
                    },
                }
        connection = None
        try:
            connection = self.agents.connections.get(target["device_id"])
            result = await connection.request(command)
        except (DeviceOffline, OSError) as exc:
            if name == "terminal_control":
                return self.unknown(row, str(exc))
            # A lookup says nothing about the original dispatch. Even an exec may
            # have reached the device once we entered connection.request().
            if command["action"] != "exec" or connection is not None:
                return self.unavailable(row, str(exc))
            result = {"error": str(exc), "executed": False}
        if result.get("status") == "not_found":
            return self.unknown(row, "original_terminal_not_confirmed")
        if result.get("run_id") not in (None, row.run_id):
            raise ValueError("local_terminal_run_mismatch")
        if (
            connection is not None
            and command["action"] == "exec"
            and args.get("wait_for_result") is not False
            and result.get("admitted") is True
            and result.get("pending")
        ):
            # run_command's own contract on both computers: about 5 s of output, or the
            # exit, with the first result (the Manager waits 4.5 s). An early error, such
            # as a watcher started outside its repository, is seen before any wait.
            first = {
                "type": "command",
                "resource": "terminal",
                "action": "read",
                "id": f"terminal-first-read:{request_id}",
                "run_id": row.run_id,
                "arguments": {"wait_seconds": FIRST_RESULT_SECONDS},
            }
            try:
                observed = await connection.request(first)
            except (DeviceOffline, OSError):
                observed = {}
            if observed.get("run_id") not in (None, row.run_id):
                raise ValueError("local_terminal_run_mismatch")
            if observed.get("run_id") == row.run_id:
                # A report on this run: its later status and output. The admission's own
                # facts stay the exec's.
                result = {
                    **result,
                    **observed,
                    **{key: result[key] for key in ADMISSION if key in result},
                }
            # Otherwise (offline, refused, unconfirmed) only this observation is lost; the
            # admitted run stands as admitted.
        error = result.get("error")
        if error and (
            result.get("executed") is False
            or (isinstance(error, dict) and error.get("executed") is False)
        ):
            code = error["code"] if isinstance(error, dict) else str(error)
            if command["action"] in {"get", "read"}:
                return self.unavailable(row, code)
            result = {
                **result,
                "status": "failed",
                "pending": False,
                "error": code,
                "error_details": error,
            }
            if command["action"] == "exec":
                result["completion"] = {
                    "run_id": row.run_id,
                    "status": "failed",
                    "pending": False,
                    "executed": False,
                    "error": code,
                }
        if result.get("status") == "unknown":
            result = {**result, "pending": True, "uncertain": True}
        gone = next(
            (r for r in (result.get("error"), result.get("reason")) if r in LOCAL_PROCESS_MISSING),
            None,
        )
        if gone and command["action"] in {"cancel", "close"} and not result.get("completion"):
            # The device has nothing left to stop. Keep the original run open to
            # late evidence, and retire only this cleanup from the maintenance scan.
            result = {
                **self.unavailable(row, gone),
                "cleanup": {"action": command["action"], "reason": gone},
            }
            await self._record(row, result)
        if name in {"terminal_exec", "get_code_run_by_request"} or isinstance(
            result.get("completion"), dict
        ):
            await self._record(row, result)
        return {
            "device_id": target["device_id"],
            "request_id": row.request_id,
            "run_id": row.run_id,
            **result,
        }

    async def receive(self, device_id: str, event: dict[str, Any]) -> None:
        row = await self.tasks.get(event["request_id"])
        target = terminal_target(row) if row is not None else None
        if target is None or target["device_id"] != device_id:
            raise ValueError("local_terminal_event_device_mismatch")
        if row is None or row.run_id != event["run_id"]:
            raise ValueError("local_terminal_event_run_mismatch")
        await self.tasks.receive(event)

    @staticmethod
    def view(row: SandboxTaskRunModel) -> dict[str, Any]:
        target = terminal_target(row)
        assert target is not None
        receipt = _terminal_receipt(row)
        return {
            "request_id": row.request_id,
            "run_id": row.run_id,
            **target,
            "status": receipt.get("status", "unknown"),
            "pending": receipt.get("pending", row.status == "waiting"),
            "uncertain": receipt.get("uncertain", "status" not in receipt),
            **{key: receipt[key] for key in ("exit_code", "error") if key in receipt},
            "created_at": row.created_at.isoformat(),
            "updated_at": row.updated_at.isoformat(),
        }

    async def list_runs(
        self,
        actor: str,
        *,
        device_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        target = func.json_extract(SandboxTaskRunModel.source_json, "$.terminal_target.device_id")
        async with self.database.read_session() as reader:
            person = await require_person(reader, actor)
            if device_id is not None:
                device = await reader.get(ClientDeviceModel, device_id)
                if (
                    device is None
                    or device.purpose != "connector"
                    or not await same_person_id(reader, device.person_id, actor)
                ):
                    raise ClientError("not_found")
                target_condition = target == device_id
            else:
                devices = select(ClientDeviceModel.id).where(
                    ClientDeviceModel.purpose == "connector",
                    person_family_condition(ClientDeviceModel.person_id, person),
                )
                target_condition = target.in_(devices)
            statement = select(SandboxTaskRunModel).where(
                target_condition,
                person_family_condition(
                    func.json_extract(SandboxTaskRunModel.source_json, "$.actor_person_id"), person
                ),
            )
            if cursor is not None:
                statement = statement.where(SandboxTaskRunModel.request_id > cursor)
            rows = list(
                await reader.scalars(
                    statement.order_by(SandboxTaskRunModel.request_id).limit(limit + 1)
                )
            )
        return {
            "items": [self.view(row) for row in rows[:limit]],
            "next_cursor": rows[limit - 1].request_id if len(rows) > limit else None,
        }

    async def read(self, actor: str, run_id: str, cursor: int = 0) -> dict[str, Any]:
        result = await self.execute(
            "terminal_read",
            {"run_id": run_id, "cursor": cursor},
            request_id=f"desktop-terminal-read:{uuid4()}",
            source={"actor_person_id": actor},
        )
        row = await self.tasks.by_run(run_id)
        assert row is not None
        return {**self.view(row), **result}

    async def control(
        self,
        actor: str,
        run_id: str,
        request_id: str,
        action: str,
    ) -> dict[str, Any]:
        try:
            result = await self.execute(
                "terminal_control",
                {"run_id": run_id, "action": action},
                request_id=f"device-control:{actor}:{request_id}",
                source={"actor_person_id": actor},
            )
        except ValueError as exc:
            if str(exc) == "connector_request_idempotency_conflict":
                raise ClientError("idempotency_conflict") from None
            raise
        return {**result, "request_id": request_id, "run_id": run_id}

    async def control_receipt(
        self,
        actor: str,
        run_id: str,
        request_id: str,
    ) -> dict[str, Any]:
        row = await self.original_run(run_id, actor)
        target = terminal_target(row)
        assert target is not None

        try:
            connection = await self.connection(target["device_id"], actor)
            result = await connection.request(
                {
                    "type": "command",
                    "resource": "terminal",
                    "action": "get",
                    "id": f"control-read:{uuid4()}",
                    "run_id": run_id,
                    "arguments": {"operation_id": f"device-control:{actor}:{request_id}"},
                }
            )
        except (DeviceOffline, OSError):
            result = {
                "status": "unknown",
                "pending": True,
                "uncertain": True,
                "error": "device_offline",
            }
        except ClientError as error:
            if error.code != "unauthenticated":
                raise
            await self.authorize_run(row, actor)
            result = {
                "status": "unknown",
                "pending": True,
                "uncertain": True,
                "error": "device_authorization_ended",
            }
        if result.get("status") == "not_found":
            result = {
                **result,
                "status": "unknown",
                "pending": True,
                "uncertain": True,
                "error": "original_control_not_confirmed",
            }
        if result.get("run_id") not in (None, run_id):
            raise ClientError("not_found")
        return {**result, "request_id": request_id, "run_id": run_id}

    async def file_request(
        self,
        device_id: str,
        actor: str,
        action: str,
        arguments: dict[str, Any],
        *,
        identity: str,
        ability: str | None = None,
    ) -> dict[str, Any]:
        """One file command on the person's own computer.

        With ``ability``, on the computer of someone whose grant the ``device_id`` names.
        """
        try:
            connection = await (
                self.connection(device_id, actor)
                if ability is None
                else self.granted(device_id, actor, ability, closing=action == "release")
            )
            result = await connection.request(
                {
                    "type": "command",
                    "resource": "file",
                    "action": action,
                    "id": identity,
                    "arguments": arguments,
                }
            )
        except (DeviceOffline, OSError):
            if ability is not None:
                # Copying again is safe: nothing that arrived is ever replaced.
                raise WorkspaceError("device_offline") from None
            if action not in {"write", "get"}:
                raise WorkspaceError("device_file_read_unavailable") from None
            return {
                "status": "unknown",
                "pending": True,
                "uncertain": True,
                "error": "device_file_write_not_confirmed",
                "request_id": identity,
                "transfer_id": arguments["transfer_id"],
                "path": arguments["path"],
            }
        if result.get("error"):
            error = result["error"]
            raise WorkspaceError(str(error.get("code") if isinstance(error, dict) else error))
        if result.get("status") == "unknown":
            if action not in {"write", "get", "receive", "received"}:
                raise WorkspaceError("device_file_read_unavailable")
            return {**result, "pending": True, "uncertain": True}
        return result

    @asynccontextmanager
    async def open_file(
        self,
        device_id: str,
        actor: str,
        path: str,
        *,
        request_id: str,
    ) -> AsyncIterator[tuple[dict[str, Any], Callable[[int], Awaitable[bytes]]]]:
        """One selected file version: its stat and a reader of its original parts.

        The reader returns ``wanted`` bytes, fewer only at the end of the selection;
        the receiver checks the whole file against the stat's sha256. Someone else's
        computer opens only a file of its one shared folder.
        """
        ability = FETCH_FILES if await ComputerGrants(self.agents).exists(device_id) else None
        metadata = await self.file_request(
            device_id,
            actor,
            "stat" if ability is None else "fetch",
            {"path": path},
            identity=f"{request_id}:stat",
            ability=ability,
        )
        transfer_id = metadata["transfer_id"]
        buffered = bytearray()
        offset = 0

        async def stream(wanted: int) -> bytes:
            nonlocal offset
            while len(buffered) < wanted and offset < metadata["size"]:
                part = await self.file_request(
                    device_id,
                    actor,
                    "read",
                    {"transfer_id": transfer_id, "version": metadata["version"], "offset": offset},
                    identity=f"{request_id}:read:{offset}",
                    ability=ability,
                )
                data = base64.b64decode(part["data_base64"], validate=True)
                buffered.extend(data)
                offset += len(data)
                if part["eof"] or not data:
                    break
            data = bytes(buffered[:wanted])
            del buffered[:wanted]
            return data

        try:
            yield (
                {
                    **metadata,
                    "device_id": device_id,
                    "name": metadata.get("name") or path.replace("\\", "/").rsplit("/", 1)[-1],
                },
                stream,
            )
        finally:
            try:
                await self.file_request(
                    device_id,
                    actor,
                    "release",
                    {"transfer_id": transfer_id},
                    identity=f"{request_id}:release",
                    ability=ability,
                )
            except (ConnectionError, OSError, WorkspaceError) as exc:
                logging.getLogger(__name__).warning(
                    "device_file_release_failed transfer=%s category=%s",
                    transfer_id,
                    type(exc).__name__,
                )

    @asynccontextmanager
    async def download(
        self,
        device_id: str,
        actor: str,
        path: str,
        *,
        request_id: str,
        expected_version: str | None = None,
        max_bytes: int | None = None,
    ) -> AsyncIterator[tuple[Path, dict[str, Any]]]:
        async with self.open_file(device_id, actor, path, request_id=request_id) as (
            metadata,
            stream,
        ):
            if max_bytes is not None and metadata["size"] > max_bytes:
                raise WorkspaceError("workspace_media_too_large")
            if expected_version is not None and expected_version not in (
                metadata["version"],
                metadata["sha256"],
            ):
                raise WorkspaceError("version_conflict")
            with tempfile.TemporaryDirectory(prefix="yuki-device-file-") as temporary:
                local = Path(temporary) / "content"
                digest = hashlib.sha256()
                size = 0
                with local.open("wb") as output:
                    while data := await stream(65536):
                        await asyncio.to_thread(output.write, data)
                        digest.update(data)
                        size += len(data)
                if size != metadata["size"] or digest.hexdigest() != metadata["sha256"]:
                    raise WorkspaceError("file_changed_during_transfer")
                yield local, metadata

    async def _destination(self, computer: str, destination: str) -> tuple[bool, str]:
        """Someone else's computer takes only a file name and chooses the folder itself."""
        if not await ComputerGrants(self.agents).exists(computer):
            return False, destination
        return True, destination.replace("\\", "/").rsplit("/", 1)[-1]

    async def upload(
        self,
        device_id: str,
        actor: str,
        stream: Callable[[int], Awaitable[bytes]],
        size: int,
        sha256: str,
        destination: str,
        *,
        request_id: str,
    ) -> dict[str, Any]:
        """Write one source of known size and hash; the Connector checks the whole file."""
        granted, destination = await self._destination(device_id, destination)
        offset = 0
        while True:
            wanted = min(65536, size - offset)
            data = await stream(wanted)
            if len(data) != wanted:
                raise WorkspaceError("source_stream_incomplete")
            final = offset + len(data) == size
            result = await self.file_request(
                device_id,
                actor,
                "receive" if granted else "write",
                {
                    "path": destination,
                    "transfer_id": request_id,
                    "offset": offset,
                    "data_base64": base64.b64encode(data).decode(),
                    "final": final,
                    "size": size,
                    "sha256": sha256,
                },
                identity=f"{request_id}:write:{offset}",
                ability=RECEIVE_FILES if granted else None,
            )
            offset += len(data)
            # The Connector folds an earlier part's receipt into its journal state,
            # which keeps status "unknown"; the recorded next offset confirms it.
            if final or result.get("next_offset") != offset:
                return result

    async def upload_result(
        self,
        device_id: str,
        actor: str,
        destination: str,
        *,
        request_id: str,
    ) -> dict[str, Any] | None:
        granted, destination = await self._destination(device_id, destination)
        result = await self.file_request(
            device_id,
            actor,
            "received" if granted else "get",
            {"transfer_id": request_id, "path": destination},
            identity=f"{request_id}:get:{uuid4()}",
            ability=RECEIVE_FILES if granted else None,
        )
        # A part of a received file goes on in its own folder; a part of an ordinary copy
        # may stand in for a file the person has there, so it is reported instead.
        unfinished = granted and result.get("uncertain")
        return None if unfinished or result.get("status") == "not_found" else result
