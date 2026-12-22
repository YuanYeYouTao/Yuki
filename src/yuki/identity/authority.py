"""Current authority belongs to the permanent Person, independently of accounts."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.identity.db_models import CanonicalPersonModel, IdentityBindingModel
from yuki.identity.person_identity import person_enabled_condition, same_person_id


async def require_counterpart(
    session: AsyncSession, conversation: CanonicalConversationModel, person_id: str
) -> None:
    """A private Conversation still belongs to this enabled Person, and so does its account."""
    binding = (
        await session.get(IdentityBindingModel, conversation.identity_binding_id)
        if conversation.identity_binding_id is not None
        else None
    )
    if (
        conversation.person_id is None
        or not await same_person_id(session, conversation.person_id, person_id)
        or (binding is not None and binding.status == "ended")
    ):
        raise ValueError("task_target_changed")
    if not await session.scalar(select(person_enabled_condition(person_id))):
        raise ValueError("task_actor_disabled")


async def person_is_superuser(session: AsyncSession, person_id: str | None) -> bool:
    """Read the current qualification without reviving a disabled original source."""
    if person_id is None:
        return False
    original, root = aliased(CanonicalPersonModel), aliased(CanonicalPersonModel)
    return bool(
        await session.scalar(
            select(root.is_superuser)
            .select_from(original)
            .join(root, root.id == func.coalesce(original.merged_into_person_id, original.id))
            .where(
                original.id == person_id,
                original.enabled.is_(True),
                root.enabled.is_(True),
            )
        )
    )
