"""Finite chat routing to Conversation, self-service, and management adapters."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from yuki.admin.config_service import RuntimeConfigService
from yuki.admin.control_resolution import ControlAccess
from yuki.automation.repository import AutomationRepository
from yuki.automation.service import AutomationService
from yuki.automation.worker import AutomationWorker
from yuki.concurrency import ConcurrencyManager
from yuki.config import Settings
from yuki.conversation.scope import runtime_conversation_key
from yuki.conversation.scope_repository import ConversationScopeRepository
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.messages import ChatTool, InboundMessage, OutboundMessage
from yuki.domain.profiles import UserProfileSnapshot
from yuki.gateway.media import PlatformMediaGateway
from yuki.memory.service import MemoryFactService
from yuki.model_runtime.executor import TaskModelExecutor
from yuki.model_runtime.repository import ModelInvocationRepository
from yuki.persistence.repositories import PeopleRepository
from yuki.plugin_host.command_adapter import PluginCommandAdapter
from yuki.plugin_host.direct_command_router import DirectCommandMatch
from yuki.runtime.work_repository import WorkRepository
from yuki.sandbox.command_secrets import CommandSecrets
from yuki.sandbox.resource_cleanup import TaskRetirement
from yuki.services.admin.memory_admin import MemoryAdminService
from yuki.services.admin.preference_admin import PreferenceAdminService
from yuki.services.automation_commands import AutomationCommandHandler
from yuki.services.commands.admin import AdminChatCommands
from yuki.services.commands.catalog import SECRET
from yuki.services.commands.conversation import ConversationCommands
from yuki.services.commands.help import SELF_HELP
from yuki.services.commands.identity import OWN_ERASURE
from yuki.services.commands.lookup import Lookup
from yuki.services.commands.memory import MemoryCommands
from yuki.services.commands.models import ModelCommands
from yuki.services.commands.secrets import SecretCommands
from yuki.services.config_commands import ConfigCommandHandler
from yuki.services.management_tool import ManagementTool, admin_actor
from yuki.services.policies import CommandName
from yuki.services.profile_commands import ProfileCommandHandler
from yuki.services.turn_coordinator import ConversationTurnCoordinator
from yuki.services.vision_service import VisionService

if TYPE_CHECKING:
    from yuki.admin.operations import AdminOperations
    from yuki.admin.queries import AdminQueries


@dataclass(frozen=True, slots=True)
class CommandExecution:
    text: str
    record_reply: bool = True
    outbound: OutboundMessage | None = None
    compact_focus: str | None = None


class CommandService:
    def __init__(
        self,
        *,
        settings: Settings,
        people: PeopleRepository,
        memories: MemoryFactService,
        concurrency: ConcurrencyManager,
        platform_connected: Callable[[ConversationScope], bool],
        model_executor: TaskModelExecutor,
        chat_tools: Callable[[], Awaitable[tuple[ChatTool, ...]]],
        runtime_config: RuntimeConfigService,
        memory_admin: MemoryAdminService,
        preference_admin: PreferenceAdminService,
        conversation_scopes: ConversationScopeRepository,
        admin_operations: AdminOperations,
        admin_queries: AdminQueries,
        vision_service: VisionService | None,
        automation_service: AutomationService,
        automation_repository: AutomationRepository,
        automation_worker: AutomationWorker,
        turn_coordinator: ConversationTurnCoordinator,
        plugin_commands: PluginCommandAdapter,
        model_invocations: ModelInvocationRepository,
        external_agents: TaskRetirement,
    ) -> None:
        self._people, self._runtime_config = people, runtime_config
        self._external_agents = external_agents
        self._concurrency, self._turn_coordinator = concurrency, turn_coordinator
        self._plugin_commands = plugin_commands
        self._control = ControlAccess(people._database)
        memory_commands = MemoryCommands(memory_admin)
        self._profiles = ProfileCommandHandler(
            people=people,
            memories=memories,
            memory=memory_commands,
            preference_admin=preference_admin,
            control=self._control,
        )
        self._config = ConfigCommandHandler(
            runtime_config=runtime_config,
            operations=admin_operations,
        )
        self._automations = AutomationCommandHandler(
            settings=settings, automation_service=automation_service
        )
        self._conversation = ConversationCommands(
            settings=settings,
            conversation_scopes=conversation_scopes,
            people=people,
            concurrency=concurrency,
            platform_connected=platform_connected,
            model_executor=model_executor,
            runtime_config=runtime_config,
            vision=vision_service,
            automation_repository=automation_repository,
            automation_worker=automation_worker,
        )
        self.secrets = SecretCommands(
            CommandSecrets(people.database, settings.model_profiles_file),
            self._control,
            admin_operations.model,
            settings,
        )
        self._admin = AdminChatCommands(
            operations=admin_operations,
            queries=admin_queries,
            config=self._config,
            profiles=self._profiles,
            memory=memory_commands,
            models=ModelCommands(
                settings,
                model_invocations,
                admin_operations.model,
                model_executor,
                chat_tools,
                self.secrets.provider,
            ),
            lookup=Lookup(runtime_config.registry),
        )
        # The model's one management tool runs exactly the commands typed as /ai admin.
        self._admin.attach(SECRET, self.secrets.run)
        self.management = ManagementTool(self._admin, self._control)

    async def agreed_command(self, message: InboundMessage) -> CommandName | None:
        """What a bare “确认 N” of the person who was asked runs, without a model."""
        request = await self.management.requested(message)
        if request is None:
            return None
        # Erasing one's own data is the existing command with its own conversation guards.
        return CommandName.FORGETME if request[1] == OWN_ERASURE else CommandName.CONFIRM

    async def erase_confirmed(self, message: InboundMessage) -> CommandExecution:
        """Run inside the person's conversation gates after the Bot checked the reply."""
        principal = await self._control.principal_for_person(message.person_id)
        deleted = await self._people.delete_person_id(
            principal.principal_id.text, self._external_agents
        )
        return CommandExecution(
            "已彻底删除与你当前人物关联的人物、记忆、成员关系和可归属聊天事件。"
            if deleted
            else "没有找到与你当前人物关联的数据。",
            record_reply=False,
        )

    async def execute_direct_plugin(
        self, message: InboundMessage, identity: ConversationScope, match: DirectCommandMatch
    ) -> CommandExecution:
        runtime = await self._runtime_config.snapshot(
            user_id=message.person_id, group_id=message.space_id
        )
        return CommandExecution(
            await self._plugin_commands.execute_direct(
                message=message, identity=identity, match=match, runtime=runtime
            )
        )

    async def execute(  # noqa: C901, PLR0912
        self,
        command: CommandName,
        message: InboundMessage,
        identity: ConversationScope,
        profile: UserProfileSnapshot,
        argument: str,
        started: float,
        gateway: PlatformMediaGateway | None = None,
    ) -> CommandExecution:
        principal = await self._control.principal_for_person(message.person_id)
        is_superuser = "superuser" in principal.roles
        conversation_key = runtime_conversation_key(identity=identity, inbound=message)
        actor = admin_actor(
            message,
            conversation_key,
            person_id=principal.principal_id.text,
            is_superuser=is_superuser,
        )
        if command is CommandName.HELP:
            text = SELF_HELP
        elif command in {CommandName.NEW, CommandName.COMPACT}:
            if message.scope_type is ScopeType.GROUP and not is_superuser:
                text = "权限不足：群聊新会话和公共历史压缩仅限超级管理员。"
            elif command is CommandName.COMPACT:
                return CommandExecution("", record_reply=False, compact_focus=argument)
            else:
                text = "已为当前会话开始新的历史窗口；永久聊天账本和长期记忆仍然保留。"
        elif command is CommandName.STATUS:
            text = await self._conversation.status(identity, conversation_key)
        elif command is CommandName.STOP:
            if message.conversation_id:
                await WorkRepository(self._people._database).cancel(message.conversation_id)
            cancelled = await self._concurrency.cancel(conversation_key)
            cancelled = (
                await self._turn_coordinator.cancel_interruptible(conversation_key) or cancelled
            )
            text = "已取消当前 AI 请求。" if cancelled else "当前没有正在处理的 AI 请求。"
        elif command is CommandName.PING:
            text = f"pong ({(time.perf_counter() - started) * 1000:.1f} ms)"
        elif command is CommandName.WHOAMI:
            text = await self._profiles.whoami(message, profile, argument)
        elif command is CommandName.FORGETME:
            if argument:
                text = "该命令不接受参数，只能删除发送者本人数据。"
            else:
                text = await self._admin.execute(principal, actor, OWN_ERASURE, self.management.ask)
        elif command is CommandName.MEMORY:
            text = await self._profiles.memory(actor=actor, argument=argument)
        elif command is CommandName.PREFERENCE:
            text = await self._profiles.preference(actor=actor, argument=argument)
        elif command is CommandName.AUTOMATION:
            text = await self._automations.execute(
                message=message, identity=identity, argument=argument
            )
        elif command is CommandName.PLUGIN:
            runtime = await self._runtime_config.snapshot(
                user_id=message.person_id, group_id=message.space_id
            )
            text = await self._plugin_commands.execute(
                message=message, identity=identity, argument=argument, runtime=runtime
            )
        elif command is CommandName.CONFIRM:
            text = await self.management.confirmed(message, actor, principal)
        elif command is CommandName.ADMIN:
            text = await self._admin.execute(principal, actor, argument, self.management.ask)
        else:
            text = "未知命令，请使用 /ai help 查看帮助。"
        return CommandExecution(text=text)
