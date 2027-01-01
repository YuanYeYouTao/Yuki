"""The one runner of management commands, behind ``/ai admin`` and the ``yuki`` tool."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from yuki.admin.authority.command_types import ControlCommandError
from yuki.admin.authority.principal import ControlPrincipal
from yuki.admin.authority.problems import ControlQueryError, ProblemCode
from yuki.admin.config_files import ConfigFileError
from yuki.admin.models import AdminActor
from yuki.client_api.errors import ClientError
from yuki.identity.db_models import CanonicalSpaceModel
from yuki.identity.errors import CanonicalIdentityError
from yuki.services.commands.catalog import (
    WHO_MAY,
    CommandRefused,
    Family,
    Parsed,
    UsageProblem,
    help_text,
    parse,
    usage,
    written,
)
from yuki.services.commands.confirmation import Confirmable
from yuki.services.commands.group import GROUP_BOT_ACTIONS
from yuki.services.commands.identity import STATE, IdentityAdminCommands
from yuki.services.commands.lookup import Lookup, Source
from yuki.services.commands.memory import MemoryCommands
from yuki.services.commands.models import ModelCommands
from yuki.services.commands.operation import change_operation
from yuki.services.commands.platforms import PlatformCommands
from yuki.services.commands.plugins import PluginAdminCommands
from yuki.services.commands.results import Caller, changed, render_result
from yuki.services.commands.work import WorkAdminCommands
from yuki.services.config_commands import ConfigCommandHandler
from yuki.services.profile_commands import ProfileCommandHandler

if TYPE_CHECKING:
    from yuki.admin.operations import AdminOperations
    from yuki.admin.queries import AdminQueries

# What a domain's machine code means for the person who asked.
PROBLEM_TEXT = {
    ProblemCode.UNAUTHENTICATED: "身份已经失效。",
    ProblemCode.CAPABILITY_DENIED: "执行时你已经没有这项权限，没有修改。",
    ProblemCode.NOT_FOUND: "没有找到这个对象，核对编号。",
    ProblemCode.VALIDATION_ERROR: "参数或当前配置不合法，没有修改。",
    ProblemCode.VERSION_CONFLICT: "刚被别处改过，没有覆盖。先重新查看，再决定要不要改。",
    ProblemCode.IDEMPOTENCY_CONFLICT: "这次请求已经执行过另一个内容，没有再执行。",
    ProblemCode.STATE_MISMATCH: "当前状态对不上，没有修改。",
    ProblemCode.PRECONDITION_FAILED: "当前状态不允许这个操作，没有修改。",
    ProblemCode.SECRET_NOT_READABLE: "密钥不能在聊天里读取。",
    ProblemCode.OPERATION_UNAVAILABLE: "这个功能现在不可用。",
}

type Handler = Callable[[Caller, str, str], Awaitable[Any]]
type Ask = Callable[[Parsed, Caller], Awaitable[dict[str, object]]]


class AdminChatCommands:
    def __init__(
        self,
        *,
        operations: AdminOperations,
        queries: AdminQueries,
        config: ConfigCommandHandler,
        profiles: ProfileCommandHandler,
        memory: MemoryCommands,
        models: ModelCommands,
        lookup: Lookup,
    ) -> None:
        self.lookup = lookup
        self.lookup.sources.append(models.entries)
        self.operations, self.queries = operations, queries
        self.config, self.profiles, self.memory, self.models = config, profiles, memory, models
        identity = IdentityAdminCommands(operations, queries)
        # Every family of the catalog has exactly one handler, here or through attach().
        self.handlers: dict[str, Handler] = {
            "config": config.run,
            "model": models.run,
            "platform": PlatformCommands(operations.platform).run,
            "plugin": PluginAdminCommands(operations, queries).run,
            "work": WorkAdminCommands(operations, queries).run,
            "group": self._group,
            "person": identity.person,
            "binding": identity.binding,
            "presence": identity.presence,
            "memory": self._memory,
            "preference": self._preference,
            "operation": self._operation,
        }
        # What an irreversible command would touch, told before anybody confirms it.
        self.impacts: dict[str, Handler] = {
            "model": models.delete_impact,
            "person": identity.person_impact,
            "binding": identity.binding_impact,
            "presence": identity.presence_impact,
        }

    def attach(
        self,
        family: Family,
        run: Handler,
        *,
        impact: Handler | None = None,
        entries: Source | None = None,
    ) -> None:
        """Give a family of the catalog its handler, where its services exist."""
        self.handlers[family.name] = run
        if impact is not None:
            self.impacts[family.name] = impact
        if entries is not None:
            self.lookup.sources.append(entries)

    @staticmethod
    def admit(parsed: Parsed, caller: Caller) -> None:
        """Who may use the command is declared once, in the catalog; domains check again."""
        command, name = parsed.command, written(parsed.family, parsed.command, "")
        if command.requires_message and caller.actor.trigger_event_id is None:
            raise CommandRefused(
                "own_message_required",
                f"“{name}”只限{WHO_MAY[command.who]}，需本人当轮发消息要求，定时任务不能执行。",
            )
        if command.who != "everyone" and caller.principal is None:
            raise CommandRefused(
                "own_message_required",
                f"“{name}”只限{WHO_MAY[command.who]}，而且要本人自己发消息或用自己的定时任务要求。"
                "引用、转发、自主工作、插件和子任务都不算。",
            )
        if command.who == "superuser" and not caller.superuser:
            raise CommandRefused("superuser_required", f"“{name}”只限超级管理员。")
        if command.private and caller.actor.space_id is not None:
            raise CommandRefused(
                "private_chat_required", f"“{name}”的结果含私人内容，只在私聊里返回。"
            )

    async def answer(self, line: str, caller: Caller, *, ask: Ask | None = None) -> Any:
        """Run one command line; a refusal is raised with the text the caller reads."""
        word, _, rest = line.strip().partition(" ")
        if word.casefold() == "help":
            return help_text(rest)
        if word.casefold() == "manual":
            return self.lookup.manual(rest)
        if word.casefold() == "search":
            return await self.lookup.search(rest, caller)
        parsed = parse(line)
        self.admit(parsed, caller)
        if parsed.command.irreversible:
            if ask is None:
                raise CommandRefused("own_message_required", "需要本人发消息确认。")
            reply = await ask(parsed, caller)
            return f"{reply['affects']}\n请单独回复“确认 {reply['confirm']}”后执行。"
        return await self.run(parsed, caller)

    async def run(self, parsed: Parsed, caller: Caller) -> Any:
        """Run an admitted command and translate every domain refusal."""
        return await self._handled(self.handlers, parsed, caller)

    async def impact(self, parsed: Parsed, caller: Caller) -> Confirmable:
        impact = await self._handled(self.impacts, parsed, caller)
        if isinstance(impact, Confirmable):
            return impact
        return Confirmable(
            str(impact), written(parsed.family, parsed.command, " ".join(parsed.argument.split()))
        )

    @staticmethod
    async def _handled(handlers: dict[str, Handler], parsed: Parsed, caller: Caller) -> Any:
        try:
            return await handlers[parsed.family.name](caller, parsed.command.name, parsed.argument)
        except UsageProblem as exc:
            shown = usage(parsed.family, parsed.command, prefix=caller.prefix)
            raise CommandRefused(
                exc.code, "\n".join(part for part in (exc.message, shown) if part)
            ) from None
        except (ControlCommandError, ControlQueryError) as exc:
            details = exc.problem.details
            raise CommandRefused(
                str(details.get("error") or exc.problem.code.value),
                str(details.get("reason") or PROBLEM_TEXT.get(exc.problem.code, "没有完成。")),
            ) from exc
        except CanonicalIdentityError as exc:
            raise CommandRefused("not_found", PROBLEM_TEXT[ProblemCode.NOT_FOUND]) from exc
        except (ClientError, ConfigFileError) as exc:
            code = exc.code if isinstance(exc, ClientError) else exc.category
            known = {item.value: text for item, text in PROBLEM_TEXT.items()}
            raise CommandRefused(code, known.get(code, "没有完成。")) from exc
        except (ValueError, LookupError, PermissionError) as exc:
            raise CommandRefused("not_done", str(exc)) from exc

    async def execute(
        self, principal: ControlPrincipal, actor: AdminActor, argument: str, ask: Ask
    ) -> str:
        """The typed ``/ai admin``: it never depends on a model."""
        caller = Caller(actor, principal, prefix="/ai admin ")
        try:
            return render_result(await self.answer(argument.strip() or "help", caller, ask=ask))
        except CommandRefused as exc:
            if exc.code in {item.value for item in ProblemCode}:
                return f"操作未完成：{exc.code}。{exc.message}"
            return f"操作未完成：{exc.message}"

    async def _bot_mark(self, caller: Caller, marked: bool | None, argument: str) -> Any:
        if caller.actor.space_id is None:
            raise CommandRefused("group_chat_required", "请在要管理的群里操作。")
        try:
            result = await self.operations.group.bot_mark(
                caller.person, caller.actor, argument, marked=marked
            )
        except ControlCommandError as exc:
            if exc.problem.code == ProblemCode.BINDING_AMBIGUOUS:
                raise UsageProblem(
                    "请在本条消息中实际 @ 一位群成员，或指定本群的 Account ID。"
                ) from exc
            raise
        result["scope"] = "仅本平台群的这个账号。取消只清手动标记，平台识别和全局设置独立生效。"
        if marked is not None:
            back = "mark" if result["before"] else "unmark"
            result["change"] = changed(
                "本群账号机器人标记",
                result.pop("before"),
                result["bot_marked"],
                effective="对之后的本群消息生效" if result["changed"] else "标记未改变",
                undo=(
                    f"{caller.prefix}group bot {back} {result['account_id']}"
                    if result["changed"]
                    else "无需撤回"
                ),
            )
        return result

    async def _group(self, caller: Caller, action: str, argument: str) -> Any:
        if action == "list":
            return await self.operations.group.directory(caller.person, argument)
        if action == "live":
            presence, _, query = argument.partition(" ")
            return await self.operations.platform.groups(caller.person, presence, query.strip())
        if action in GROUP_BOT_ACTIONS:
            marked, _ = GROUP_BOT_ACTIONS[action]
            return await self._bot_mark(caller, marked, argument)
        if action not in {"enable", "disable"} or not argument or len(argument.split()) > 1:
            raise UsageProblem()
        principal, actor = caller.person, caller.actor
        space = actor.space_id if argument.casefold() == "current" else argument
        if space is None:
            raise UsageProblem("当前消息不在群聊中，请指定 Space ID。")
        enabled = action == "enable"
        before = not enabled

        async def revision() -> int:
            nonlocal before
            async with self.operations.executor.database.read_session() as session:
                row = await session.get(CanonicalSpaceModel, space)
                if row is None:
                    raise ValueError("没有找到该 Space。私聊用 group list 查群名或群号。")
                before = row.enabled
                return row.revision

        command = await self.operations.executor.prepare_chat_command(
            principal, actor, payload={"action": action, "enabled": enabled}, revision=revision
        )
        await self.operations.group.set_enabled(principal, space, command, enabled=enabled)
        back = "disable" if enabled else "enable"
        return (
            f"已{STATE[enabled]}群 {space}：{STATE[before]} → {STATE[enabled]}，已立即生效。"
            f"撤回：{caller.prefix}group {space} {back}"
        )

    async def _memory(self, caller: Caller, action: str, argument: str) -> str:
        return await self.memory.run(
            caller.actor, f"{action} {argument}", admin=caller.superuser, prefix=caller.prefix
        )

    async def _preference(self, caller: Caller, action: str, argument: str) -> str:
        return await self.profiles.run_preference(
            caller.actor, action, argument, admin=caller.superuser, prefix=caller.prefix
        )

    async def _operation(self, caller: Caller, action: str, argument: str) -> Any:
        if not argument:
            raise UsageProblem("缺少操作 ID。")
        if action != "show":
            return await change_operation(
                self.operations.executor, self.memory.service, caller, action, argument
            )
        return await self.queries.operation(caller.person, argument)
