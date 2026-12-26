"""The one model tool for Yuki's own state and configuration.

It parses a command line itself, never through a shell, and runs the same commands,
permissions, receipts, history and rollback as ``/ai admin``.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from yuki.admin.authority.principal import ControlPrincipal
from yuki.admin.control_resolution import ControlAccess, ControlPrincipalLookupError
from yuki.admin.models import AdminActor
from yuki.capabilities.invocation import current_invocation
from yuki.capabilities.results import ToolExecutionResult
from yuki.domain.messages import ChatTool, InboundMessage
from yuki.persistence.models import ChatEventModel
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_source import AutomationWorkSource
from yuki.services.commands.admin import AdminChatCommands
from yuki.services.commands.catalog import CommandRefused, Parsed, parse
from yuki.services.commands.confirmation import (
    Confirmations,
    agreed_number,
    asked_view,
    own_text,
    stable_call_id,
)
from yuki.services.commands.results import Caller, render_result

if TYPE_CHECKING:
    from yuki.services.agent_tools import ToolRuntime

MANAGEMENT_TOOL = ChatTool(
    name="yuki",
    description=(
        "查看和管理你自己：状态、用量、配置、模型、插件、任务、人物、记忆等。"
        "command 是一行命令，由 Bot 直接执行，不是 shell。\n"
        "不知道命令时先查：search <词或整句话> 搜功能手册、命令和配置；help 看有哪些领域，"
        "help <领域> 看命令，help <领域> <命令> 看参数和例子；manual 看你有哪些功能和自己的架构。"
        "被问到你能做什么、现在怎么样时先查再答。\n"
        "技能是你记下的做事方法：对方要求记下、你被纠正后新做法成功、同一类事第二次做时，"
        "用 skill new 记；有相近的就改旧的。不写密钥或私聊内容。安装前向对方展示来源和全文。\n"
        "修改只按对方本人发来的消息执行，做完把“从什么改到什么、是否生效、怎么撤回”告诉对方。"
        "结果要求确认时，把影响和确认方法告诉对方就行，对方回复后由 Bot 执行。"
    ),
    parameters={
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
        "additionalProperties": False,
    },
    namespace="core.management",
    effect="write_state",
    result_cacheable=False,
)


def command_line(arguments: dict[str, object]) -> str:
    return str(arguments["command"]).strip()


def changes_something(line: str) -> bool:
    try:
        return parse(line).command.changes
    except CommandRefused:
        return False


def admin_actor(
    message: InboundMessage,
    conversation_key: str,
    *,
    person_id: str,
    is_superuser: bool,
    call_id: str | None = None,
) -> AdminActor:
    """The person's own message as the source of a management command."""
    return AdminActor(
        user_id=message.sender.user_id,
        is_superuser=is_superuser,
        trigger_message_id=message.native_message_id or "",
        trigger_event_id=message.source_event_id,
        canonical_conversation_id=message.conversation_id,
        ingress_presence_id=message.presence_id,
        conversation_key=conversation_key,
        current_group_id=message.group_id,
        bot_user_id=message.bot_user_id,
        person_id=person_id,
        space_id=message.space_id,
        platform=message.platform,
        call_id=call_id,
    )


class ManagementTool:
    def __init__(self, commands: AdminChatCommands, control: ControlAccess) -> None:
        self.commands = commands
        self._control = control
        self._database = commands.operations.executor.database
        self._confirmations = Confirmations(self._database)

    def definitions(self, _context: object) -> tuple[ChatTool, ...]:
        return (MANAGEMENT_TOOL,)

    @staticmethod
    def reads(arguments: dict[str, object]) -> bool:
        """The catalog's own mark decides whether this exact call may change anything."""
        return not changes_something(command_line(arguments))

    async def execute(self, name: str, arguments: str, runtime: ToolRuntime) -> ToolExecutionResult:
        del name
        line = command_line(json.loads(arguments))
        changes = changes_something(line)
        try:
            data = await self._answer(line, runtime)
        except CommandRefused as exc:
            return ToolExecutionResult(
                ok=False,
                error_code=exc.code,
                public_message=exc.message,
                uncertain=exc.code == "operation_unconfirmed",
                mutation_committed=None if exc.code == "operation_unconfirmed" else False,
            )
        if isinstance(data, str):
            data = {"output": data}
        elif isinstance(data, dict) and data.get("success") is False:
            return ToolExecutionResult(
                ok=False,
                data=data,
                error_code="operation_unconfirmed",
                public_message="结果尚未确认，用 operation <操作 ID> 查询，不要重复执行。",
                uncertain=True,
            )
        asked = isinstance(data, dict) and data.get("status") == "confirmation_required"
        return ToolExecutionResult(ok=True, data=data, mutation_committed=changes and not asked)

    async def _answer(self, line: str, runtime: ToolRuntime) -> Any:
        caller = await self._caller(runtime)
        word = line.partition(" ")[0].casefold()
        if word in {"", "help", "manual", "search"}:
            return await self.commands.answer(line, caller)
        parsed = parse(line)
        self.commands.admit(parsed, caller)
        run = caller.actor.trigger_message_id
        if parsed.command.changes and caller.actor.trigger_event_id is None:
            # A scheduled occurrence runs one command line once, however often it is retried.
            call_id = stable_call_id(run, line)
            caller = replace(caller, actor=replace(caller.actor, call_id=call_id))
        if not parsed.command.irreversible:
            return await self.commands.run(parsed, caller)
        return await self.ask(parsed, caller)

    async def ask(self, parsed: Parsed, caller: Caller) -> dict[str, object]:
        """Ask once per original event and reviewed command, for either entry point."""
        if caller.actor.trigger_event_id is None:
            raise CommandRefused(
                "own_message_required", "不能撤回的操作不在定时任务里执行，要本人自己发消息要求。"
            )
        impact = await self.commands.impact(parsed, caller)
        number = await self._confirmations.ask(caller.actor, impact.line)
        return asked_view(impact.line, impact.description, number)

    async def requested(self, message: InboundMessage) -> tuple[int, str] | None:
        """The irreversible command this very message agrees to, before any model reads it."""
        number = agreed_number(message)
        line = None if number is None else await self._confirmations.requested(number, message)
        return None if number is None or line is None else (number, line)

    async def confirmed(
        self, message: InboundMessage, actor: AdminActor, principal: ControlPrincipal
    ) -> str:
        """Run what the person agreed to; the same number always reaches the same receipt."""
        request = await self.requested(message)
        if request is None:
            return "没有等你确认的这一项。"
        number, line = request
        parsed = parse(line)
        caller = Caller(replace(actor, call_id=stable_call_id("confirmed", number)), principal)
        try:
            self.commands.admit(parsed, caller)
            done = await self.commands.run(parsed, caller)
        except CommandRefused as exc:
            return f"没有执行 {line}：{exc.message}"
        change = done.get("change") if isinstance(done, dict) else None
        if change is None:
            return f"已执行 {line}。\n{render_result(done)}"
        return (
            f"已执行 {line}。\n{change['what']}：{change['from']} → {change['to']}，"
            f"{change['effective']}。{change['undo']}。"
        )

    async def _own_message(self, runtime: ToolRuntime) -> ChatEventModel | None:
        """The message that started this turn, when it is the person's own request.

        Everything else, such as SELF, schedules, plugins, workers, notices and a bare
        forward, carries no request of its own and only reads what is open to everyone.
        """
        source, event_id = runtime.sandbox_source, runtime.effective_trigger_event_id
        if (
            runtime.inbound is None
            or runtime.origin is not TurnOrigin.USER_MESSAGE
            or runtime.context_plugin_id is not None
            or event_id is None
            or (
                source is not None
                and (
                    source.worker
                    or source.parent_work_id
                    or source.delegation_id
                    or source.observation_id
                    or source.plugin_id
                )
            )
        ):
            return None
        async with self._database.read_session() as session:
            event = await session.get(ChatEventModel, event_id)
        if (
            event is None
            or event.direction != "inbound"
            or event.event_kind != "message"
            or event.author_kind != "person"
            or event.suppression_status != "keeper"
            or event.author_person_id is None
            or event.author_person_id != runtime.inbound.person_id
            or not own_text(event)
        ):
            return None
        return event

    async def _caller(self, runtime: ToolRuntime) -> Caller:
        """Who asks: the person of this message or of this automation, else nobody."""
        inbound, source = runtime.inbound, runtime.sandbox_source
        event = await self._own_message(runtime)
        if event is not None and inbound is not None:
            principal = await self._principal(event.author_person_id)
            invocation = current_invocation.get()
            if principal is not None and invocation is not None:
                call_id = stable_call_id(event.canonical_event_id, invocation.invocation_key)
                return Caller(
                    admin_actor(
                        inbound,
                        runtime.conversation_key,
                        person_id=principal.principal_id.text,
                        is_superuser="superuser" in principal.roles,
                        call_id=call_id,
                    ),
                    principal,
                )
        space_id = runtime.space_id if inbound is None else inbound.space_id
        if isinstance(source, AutomationWorkSource):
            space_id = space_id or source.space_id
            principal = await self._automation_principal(runtime, source)
            if principal is not None:
                return Caller(
                    AdminActor(
                        user_id=source.actor_user_id or "",
                        is_superuser="superuser" in principal.roles,
                        trigger_message_id=(
                            f"automation:{source.automation_id}:{source.automation_run_id}"
                        ),
                        conversation_key=runtime.conversation_key,
                        canonical_conversation_id=source.conversation_id,
                        bot_user_id=source.bot_user_id or "",
                        person_id=principal.principal_id.text,
                        space_id=space_id,
                    ),
                    principal,
                )
        return Caller(
            AdminActor(
                user_id="",
                is_superuser=False,
                trigger_message_id="",
                conversation_key=runtime.conversation_key,
                space_id=space_id,
            ),
            None,
        )

    async def _principal(self, person_id: str | None) -> ControlPrincipal | None:
        try:
            return await self._control.principal_for_person(person_id)
        except ControlPrincipalLookupError:
            return None  # A disabled person asks for nothing.

    async def _automation_principal(
        self, runtime: ToolRuntime, source: AutomationWorkSource
    ) -> ControlPrincipal | None:
        """The creator of a person's automation, with the authority they have now.

        The automation's own source check already compared creator, script and conversation
        before this model request; SELF's schedules and subtasks have no person asking.
        """
        actor = runtime.actor_context
        if (
            runtime.origin is not TurnOrigin.SCHEDULED_AUTOMATION
            or runtime.context_plugin_id is not None
            or source.principal_kind != "person"
            or source.worker
            or source.parent_work_id
            or actor is None
            or actor.principal_kind != "person"
            or actor.person_id is None
        ):
            return None
        return await self._principal(actor.person_id)
