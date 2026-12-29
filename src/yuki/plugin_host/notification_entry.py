"""A plugin wait and a notification share the actual publication entry."""

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from yuki.conversation.canonical_db_models import (
    CanonicalConversationModel,
    SpaceActiveRouteModel,
    SpaceBindingIngestRouteModel,
)
from yuki.domain.conversations import ConversationScope
from yuki.identity.db_models import IdentityBindingModel, PresenceModel, SpaceBindingModel
from yuki.identity.person_identity import same_person_id
from yuki.plugin_host.db_models import PluginBackgroundTargetGrantModel, PluginInstallationModel
from yuki.plugin_host.ownership import (
    CANONICAL_OWNER_MISMATCH,
    MISSING_CANONICAL_OWNER,
    PluginOwnershipError,
    find_grant_lineage,
    require_grant_readable,
    require_live_conversation,
    resolve_grant_target_owners,
)
from yuki_plugin_sdk.errors import PluginPermissionError
from yuki_plugin_sdk.models import NotificationTarget


@dataclass(frozen=True, slots=True)
class PublicationEntry:
    plugin_id: str
    grant_id: int
    person: str | None
    space: str | None
    creator: str | None
    presence: str | None
    scope: ConversationScope


async def _entry(
    session: AsyncSession, grant: PluginBackgroundTargetGrantModel | None
) -> PublicationEntry:
    if grant is None or not grant.enabled:
        raise PluginPermissionError("notification target is not granted")
    await require_grant_readable(session, grant)
    return PublicationEntry(
        grant.plugin_id,
        grant.id,
        grant.canonical_target_person_id,
        grant.canonical_target_space_id,
        grant.canonical_created_by_person_id,
        grant.canonical_presence_id,
        await _publication_scope(session, grant),
    )


async def prepare_publication_entry(
    reader: AsyncSession, plugin_id: str, target: NotificationTarget
) -> PublicationEntry:
    person_id, space_id = await resolve_grant_target_owners(
        reader,
        target_type=target.target_type,
        target_id=target.target_id,
    )
    grant = await find_grant_lineage(
        reader,
        plugin_id=plugin_id,
        target_type=target.target_type,
        person_id=person_id,
        space_id=space_id,
        conversation_id=target.conversation_id,
    )
    return await _entry(reader, grant)


async def require_publication_entry(
    writer: AsyncSession, entry: PublicationEntry
) -> PluginBackgroundTargetGrantModel:
    installation = await writer.get(PluginInstallationModel, entry.plugin_id)
    if installation is None or not installation.enabled or installation.status != "running":
        raise PluginPermissionError("plugin is not running")
    grant = await writer.get(PluginBackgroundTargetGrantModel, entry.grant_id)
    if grant is None or await _entry(writer, grant) != entry:
        raise PluginPermissionError("notification entry changed")
    return grant


async def grant_presence(
    session: AsyncSession, conversation: CanonicalConversationModel, presence_id: str | None
) -> PresenceModel:
    if conversation.kind == "private":
        if conversation.entry_presence_id is not None:
            if presence_id is not None and presence_id != conversation.entry_presence_id:
                raise PluginOwnershipError(CANONICAL_OWNER_MISMATCH)
            presence_id = conversation.entry_presence_id
        binding: IdentityBindingModel | SpaceBindingModel | None = await session.get(
            IdentityBindingModel, conversation.identity_binding_id
        )
    else:
        binding = (
            await session.get(SpaceBindingModel, conversation.space_binding_id)
            if conversation.space_binding_id
            else None
        )
        if presence_id is None and binding is not None:
            route = await session.get(SpaceActiveRouteModel, conversation.space_id)
            if route is not None and route.space_binding_id == binding.id:
                presence_id = route.presence_id
            else:
                ingest = await session.get(SpaceBindingIngestRouteModel, binding.id)
                if ingest is not None:
                    presence_id = ingest.ingest_presence_id
    presence = await session.get(PresenceModel, presence_id) if presence_id else None
    if presence is None or binding is None or binding.platform != presence.platform:
        raise PluginOwnershipError(MISSING_CANONICAL_OWNER)
    return presence


async def _publication_scope(
    session: AsyncSession, grant: PluginBackgroundTargetGrantModel
) -> ConversationScope:
    conversation = await require_live_conversation(session, grant.canonical_conversation_id)
    presence = await grant_presence(session, conversation, grant.canonical_presence_id)
    person_matches = conversation.person_id == grant.canonical_target_person_id or (
        conversation.person_id is not None
        and grant.canonical_target_person_id is not None
        and await same_person_id(session, conversation.person_id, grant.canonical_target_person_id)
    )
    if not person_matches or conversation.space_id != grant.canonical_target_space_id:
        raise PluginOwnershipError(CANONICAL_OWNER_MISMATCH)
    if conversation.kind == "private":
        binding = await session.get(IdentityBindingModel, conversation.identity_binding_id)
        assert binding is not None
        return ConversationScope.private(
            presence.external_account_id,
            binding.external_account_id,
            platform=presence.platform,
            presence_id=presence.id,
            conversation_id=conversation.id,
            thread_id=conversation.thread_id,
        )
    space_binding = await session.get(SpaceBindingModel, conversation.space_binding_id)
    assert space_binding is not None
    return ConversationScope.group(
        presence.external_account_id,
        space_binding.external_space_id,
        platform=presence.platform,
        presence_id=presence.id,
        conversation_id=conversation.id,
        thread_id=conversation.thread_id,
    )
