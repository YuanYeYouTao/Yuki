"""Bounded Unix-socket client and deployment-stable tool contracts."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

from yuki.domain.messages import ChatTool
from yuki.sandbox.environment_tools import EXECUTION_TOOLS, environment_tools

if TYPE_CHECKING:
    from yuki.drawing.service import DrawingService
    from yuki.external_agents.local_device import LocalDeviceService
    from yuki.sandbox.command_secrets import CommandSecrets
    from yuki.sandbox.task_repository import SandboxTaskRepository

# Model tool -> Manager RPC method. Methods are the deployed Manager wire
# protocol and the original task-row payload ``{"tool": method}``; renaming a
# model tool changes only the keys here, never a method or a stored row.
MODEL_TOOL_RPC_METHODS: Mapping[str, str] = MappingProxyType(
    {
        "run_command": "terminal_exec",
        "read_command": "terminal_read",
        "control_command": "terminal_control",
        "get_environment": "environment_status",
        "computer": "computer_action",
        "browser": "browser_action",
    }
)
# Submitted methods that may already have taken effect when no answer arrives.
_MUTATING_METHODS = frozenset(
    {
        "terminal_exec",
        "terminal_control",
        "environment_service",
        "workspace_copy",
        "workspace_publish",
    }
)
# Screen/browser actions: inputs may have taken effect, reads are simply read again.
# The Manager's own bounded wait is their only time limit.
_ACTION_METHODS = {"computer_action": "computer", "browser_action": "browser"}
# Terminal methods whose settled receipt is staged for the owning Work.
_TERMINAL_METHODS = frozenset(
    {
        "terminal_exec",
        "terminal_read",
        "terminal_control",
        "environment_status",
        "environment_service",
    }
)


def sandbox_tools() -> tuple[ChatTool, ...]:
    return environment_tools()


class SandboxClient:
    def __init__(self, socket: Path, *, tasks: SandboxTaskRepository | None = None) -> None:
        self.socket = socket
        self.tasks = tasks
        self.local_devices: LocalDeviceService | None = None
        self.drawings: DrawingService | None = None
        self.command_secrets: CommandSecrets | None = None

    @asynccontextmanager
    async def stream(
        self, method: str, args: dict[str, Any]
    ) -> AsyncIterator[tuple[dict[str, Any], asyncio.StreamReader, asyncio.StreamWriter]]:
        if method not in {"display_stream", "files_read", "control_watch"}:
            raise ValueError("unknown_stream_method")
        connect = getattr(asyncio, "open_unix_connection", None)
        if connect is None:
            raise NotImplementedError("unix_stream_unavailable")
        reader, writer = await connect(str(self.socket))
        try:
            writer.write(json.dumps({"method": method, "args": args}).encode() + b"\n")
            await writer.drain()
            from yuki.sandbox.protocol import read_protocol_line

            line = await read_protocol_line(reader)
            if not line:
                # The Manager closed the stream after an uncaught error.
                raise ValueError("stream_closed_before_header")
            header = json.loads(line)
            if not isinstance(header, dict):
                raise ValueError("invalid_stream_response")
            if header.get("error"):
                raise ValueError(str(header["error"]))
            yield header, reader, writer
        finally:
            writer.close()
            await writer.wait_closed()

    async def write(
        self,
        args: dict[str, Any],
        stream: Callable[[int], Awaitable[bytes]],
        *,
        request_id: str,
    ) -> dict[str, Any]:
        """Push ``args["size"]`` source bytes into one environment file (``workspace_write``).

        The Manager answers an earlier receipt of ``request_id`` without asking for
        bytes, and checks the whole file against ``args["sha256"]`` before replacing.
        """
        connect = getattr(asyncio, "open_unix_connection", None)
        if connect is None:
            return {"error": "sandbox_unavailable", "retryable": False}
        try:
            reader, writer = await connect(str(self.socket))
        except OSError:
            return {"error": "sandbox_unavailable", "retryable": False}
        from yuki.sandbox.protocol import read_protocol_line
        from yuki.workspace.store import WorkspaceError

        try:
            message = {"method": "workspace_write", "args": args, "request_id": request_id}
            writer.write(json.dumps(message).encode() + b"\n")
            await writer.drain()
            result = json.loads(await read_protocol_line(reader))
            if result.get("ready"):
                remaining = int(args["size"])
                while remaining:
                    wanted = min(65536, remaining)
                    data = await stream(wanted)
                    if len(data) != wanted:
                        raise WorkspaceError("source_stream_incomplete")
                    writer.write(data)
                    await writer.drain()
                    remaining -= wanted
                result = json.loads(await read_protocol_line(reader))
            return cast(dict[str, Any], result)
        except (OSError, ValueError):
            # Submitted: the Manager may have written; its receipt says which.
            return {"error": "sandbox_unavailable", "retryable": False, "uncertain": True}
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def execute(  # noqa: C901, PLR0912
        self,
        name: str,
        args: dict[str, Any],
        *,
        request_id: str,
        source: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Call one Manager RPC ``name``; model tools arrive via MODEL_TOOL_RPC_METHODS."""
        private = {}
        if name == "terminal_exec" and args.get("secrets"):
            from yuki.sandbox.command_secrets import SecretError

            if "device_id" in args or self.command_secrets is None:
                return {"error": "secret_local_only", "message": "密钥只在 Yuki 自己的电脑使用。"}
            try:
                private = await self.command_secrets.for_command(source or {}, args["secrets"])
            except SecretError as exc:
                return {"error": exc.code, "message": str(exc)}
        if name == "terminal_exec" and args.get("on_finish") == "close" and self.tasks is None:
            return {"error": "close_on_finish_requires_work", "retryable": False}
        if self.local_devices is not None:
            if name in {"terminal_exec", "environment_status"} and "device_id" in args:
                return await self.local_devices.execute(
                    name,
                    args,
                    request_id=request_id,
                    source=source,
                )
            if name in {
                "terminal_read",
                "terminal_control",
                "get_code_run",
                "get_code_run_by_request",
            }:
                assert self.tasks is not None
                row = (
                    await self.tasks.get(str(args["request_id"]))
                    if name == "get_code_run_by_request"
                    else await self.tasks.by_run(str(args["run_id"]))
                )
                from yuki.external_agents.local_device import terminal_target

                if row is not None and terminal_target(row) is not None:
                    return await self.local_devices.execute(
                        name,
                        args,
                        request_id=request_id,
                        source=source,
                    )
                if row is not None and json.loads(row.progress_json).get("kind") == (
                    "external_agent"
                ):
                    return await self._native_terminal(name, args, request_id, source)
                if row is not None and json.loads(row.progress_json).get("kind") == "draw":
                    return await self._drawing(name, args, request_id)
                # A device run always has its row before dispatch. Everything else
                # (Yuki-environment rows, the Manager's own runs, and IDs nobody issued)
                # is answered by the Manager: ``run_not_found`` when it never had it.
        execution = name in EXECUTION_TOOLS
        wire_args = args
        if name == "terminal_exec":
            wire_args = {
                key: value
                for key, value in args.items()
                if key not in {"on_finish", "wait_for_result"}
            }
            if source is not None and source.get("work_id"):
                wire_args["env"] = {"YUKI_WORK_ID": source["work_id"]}
        frame: dict[str, Any] = {"method": name, "args": wire_args, "request_id": request_id}
        if name == "terminal_exec" and args.get("wait_for_result") is False:
            frame["wait_for_result"] = False
        if private:
            # A Manager without the private transport must never start a plain command.
            frame.update(method="terminal_exec_private", secret_env=private)
        message = json.dumps(frame).encode() + b"\n"
        if len(message) > 262144:
            return {"error": "request_too_large", "retryable": False}
        if execution and self.tasks is not None:
            if source is None:
                return {"error": "missing_task_source", "retryable": False}
            # Must commit before any socket write, including uncertain submissions.
            # Source never crosses into the execution container/Manager payload.
            # ``name`` is the RPC method; the original row payload keeps it.
            prepared = await self.tasks.prepare(
                request_id,
                {"tool": name, "arguments": args},
                source,
            )
            if prepared is not None and prepared.status == "completed" and prepared.run_id is None:
                return cast(dict[str, Any], json.loads(prepared.completion_json or "{}"))
        submitted = False
        try:
            observation_wait = args.get("wait_seconds", 0) if name == "terminal_read" else 0
            async with asyncio.timeout(
                None
                if name
                in {
                    "sticker_index",
                    "workspace_publish",
                    "workspace_copy",
                    "workspace_copy_result",
                    "workspace_media_read",
                    "workspace_media_validate",
                    *_ACTION_METHODS,
                }
                else 7 + observation_wait
            ):
                connect = getattr(asyncio, "open_unix_connection", None)
                if connect is None:
                    return {"error": "sandbox_unavailable", "retryable": False}
                reader, writer = await connect(
                    str(self.socket),
                    limit=(
                        28 * 1024 * 1024
                        if name == "workspace_media_read" or name in _ACTION_METHODS
                        else 262144
                    ),
                )
                try:
                    submitted = True
                    writer.write(message)
                    await writer.drain()
                    from yuki.sandbox.protocol import read_protocol_line

                    response = await read_protocol_line(reader)
                    result = json.loads(response)
                    if not isinstance(result, dict):
                        raise ValueError("invalid_response")
                    if (
                        execution
                        and self.tasks is not None
                        and not result.get("run_id")
                        and result.get("error")
                        in {
                            "environment_unavailable",
                            "sandbox_unavailable",
                            "invalid_command",
                            "invalid_tty",
                            "invalid_cwd",
                            "invalid_timeout",
                        }
                    ):
                        await self.tasks.reject(request_id, result)
                    if execution and self.tasks is not None and result.get("run_id"):
                        await self.tasks.bind_run(request_id, result["run_id"])
                    await self._stage_result(name, request_id, result)
                    return result
                finally:
                    writer.close()
                    await writer.wait_closed()
        except (OSError, ValueError, TimeoutError, NotImplementedError):
            if execution:
                recovered = await self.recover_command(request_id)
                if recovered.get("run_id"):
                    return recovered
                return {
                    "error": "sandbox_submission_unknown",
                    "uncertain": True,
                    "retryable": False,
                    "request_id": request_id,
                }
            from yuki.sandbox.environment_tools import READ_ACTIONS

            action_input = (
                name in _ACTION_METHODS
                and args.get("action") not in READ_ACTIONS[_ACTION_METHODS[name]]
            )
            return {
                "error": "sandbox_unavailable",
                "retryable": False,
                "uncertain": submitted
                and (name.startswith("acp_") or name in _MUTATING_METHODS or action_input),
            }

    async def recover_command(self, request_id: str) -> dict[str, Any]:
        """Recover the original Manager execution after a lost reply, without resubmitting."""
        result = await self.execute(
            "get_code_run_by_request", {"request_id": request_id}, request_id=request_id
        )
        if result.get("run_id") and self.tasks is not None:
            await self.tasks.bind_run(request_id, result["run_id"])
            await self._stage_result("terminal_exec", request_id, result)
        return result

    async def draw(
        self, args: dict[str, Any], *, request_id: str, source: dict[str, Any]
    ) -> dict[str, Any]:
        assert self.drawings is not None
        result = await self.drawings.draw(args, request_id=request_id, source=source)
        await self._stage_result("terminal_exec", request_id, result)
        return result

    async def _drawing(self, name: str, args: dict[str, Any], request_id: str) -> dict[str, Any]:
        assert self.drawings is not None
        run_id = str(args["run_id"])
        if name == "terminal_control":
            return {
                "kind": "draw",
                "run_id": run_id,
                "error": "drawing_cannot_be_controlled",
                "message": "画图请求发出后不能撤回或操作，会照常计费；不想要的图不发就行",
            }
        result = await self.drawings.read(run_id, args.get("wait_seconds", 0))
        await self._stage_result(name, request_id, result)
        return result

    async def _native_terminal(
        self,
        name: str,
        args: dict[str, Any],
        request_id: str,
        source: dict[str, Any] | None,
    ) -> dict[str, Any]:
        assert self.local_devices is not None
        if name == "terminal_control":
            if args["action"] not in {"cancel", "close"}:
                return {"error": "native_agent_control_requires_external_agent", "retryable": False}
            actor = self.local_devices.actor(source)
            operation = await self.local_devices.agents.repository.operation(args["run_id"], actor)
            action = "detach" if operation.action == "watch" else "cancel"
        else:
            action = "get"
        return await self.local_devices.agents.execute(
            {
                "action": action,
                **{key: args[key] for key in ("run_id", "request_id", "cursor") if key in args},
            },
            request_id,
            None if source is None else source.get("actor_person_id"),
            provenance=source,
        )

    async def _stage_result(self, name: str, request_id: str, result: dict[str, Any]) -> None:
        if (
            self.tasks is None
            or not result.get("run_id")
            or (name not in _TERMINAL_METHODS and not name.startswith("acp_"))
        ):
            return
        # Cursor views must stage the same terminal receipt as the durable outbox.
        if isinstance(result.get("completion"), dict):
            result = result["completion"]
        if result.get("pending") is not False or result.get("status") not in {
            "succeeded",
            "failed",
            "cancelled",
        }:
            return
        row = (
            await self.tasks.get(request_id)
            if name == "terminal_exec"
            else await self.tasks.by_run(str(result.get("run_id")))
        )
        if row is None:
            return
        await self.tasks.receive(
            {"request_id": row.request_id, "run_id": result["run_id"], "result": result}
        )
        from yuki.runtime.execution_receipts import current_receipts
        from yuki.runtime.work_activation import current_work_control

        receipts = current_receipts.get()
        control = current_work_control.get()
        if receipts is not None and control is not None and control.current is not None:
            if json.loads(row.source_json).get("work_id") == control.current["id"]:
                receipts.staged[row.request_id] = self.tasks
