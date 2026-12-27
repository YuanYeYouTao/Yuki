"""Connect management commands to their existing runtime services."""

from __future__ import annotations

from typing import TYPE_CHECKING

from yuki.services.commands import ops_catalog as catalog
from yuki.services.commands.ops_changes import ChangeCommands
from yuki.services.commands.ops_facts import update
from yuki.services.commands.ops_runtime import RuntimeCommands
from yuki.services.commands.ops_session import SessionCommands

if TYPE_CHECKING:
    from yuki.container import ApplicationContainer
    from yuki.services.commands.admin import AdminChatCommands


def attach_ops(app: ApplicationContainer, commands: AdminChatCommands) -> None:
    commands.attach(catalog.TRACE, app.trace_reader.run)
    facts = app.management_facts
    commands.attach(catalog.STATUS, facts.show)
    commands.attach(catalog.USAGE, facts.report)
    commands.attach(catalog.LOGS, facts.logs)
    commands.attach(catalog.UPDATE, update)
    changes = ChangeCommands(commands, facts.zone)
    commands.attach(catalog.CHANGES, changes.changes)
    commands.attach(catalog.UNDO, changes.undo)
    runtime = RuntimeCommands(app)
    commands.attach(catalog.AUTOMATION, runtime.automation)
    commands.attach(catalog.AGENT, runtime.agent)
    commands.attach(catalog.DELEGATION, runtime.delegation)
    commands.attach(catalog.ENVIRONMENT, runtime.environment, impact=runtime.restore_impact)
    commands.attach(catalog.STICKER, runtime.sticker)
    commands.attach(catalog.SESSION, SessionCommands(app.database).run)
