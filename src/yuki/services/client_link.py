"""Platform possession proof before automatic Person creation or chat admission."""

from dataclasses import dataclass
from urllib.parse import urlencode

from sqlalchemy.ext.asyncio import AsyncSession

from yuki.client_api.errors import ClientError
from yuki.client_api.identity import AccountClaimPreparation, ClientIdentityService, fingerprint
from yuki.domain.conversations import ScopeType
from yuki.domain.messages import InboundMessage
from yuki.gateway.models import ConnectionSnapshot
from yuki.gateway.registry import GatewayConnectionRegistry, RegistryClosed
from yuki.identity.canonical_repository import (
    find_identity_binding,
    find_presence,
    ingress_space_binding,
)
from yuki.identity.credentials import require_person
from yuki.identity.db_models import PresenceModel
from yuki.identity.errors import CanonicalIdentityError, IgnoredBotMessage
from yuki.identity.readers import canonical_group_policy
from yuki.identity.receipt_compat import transport_namespace
from yuki.persistence.database import write_failure_committed
from yuki.services.policies import pairing_argument
from yuki.services.rate_limit import SlidingWindowRateLimiter


def pairing_link(server: str, code: str) -> str:
    """What Yuki Desktop opens or reads from pasted text: this server and a one-time code."""
    return "yuki://pair?" + urlencode({"server": server, "code": code})


@dataclass(frozen=True, slots=True)
class _LinkSource:
    connection: ConnectionSnapshot
    binding_id: str | None
    ingress: str | None


class ClientLinkCommands:
    def __init__(
        self,
        identities: ClientIdentityService,
        registry: GatewayConnectionRegistry,
        public_url: str = "",
    ) -> None:
        self.identities, self.registry = identities, registry
        self.public_url = public_url

    def is_request(self, message: InboundMessage) -> bool:
        return pairing_argument(message) is not None

    async def _require_proof(
        self,
        session: AsyncSession,
        snapshot: ConnectionSnapshot,
        bot: object,
        message: InboundMessage,
    ) -> None:
        current = self.registry.resolve_by_handle(bot).snapshot
        presence = await session.get(PresenceModel, snapshot.presence_id)
        if (
            current != snapshot
            or presence is None
            or not presence.enabled
            or message.platform != snapshot.platform
            or presence.platform != snapshot.platform
            or presence.external_account_id != snapshot.external_account_id
            or (message.bot_user_id and message.bot_user_id != snapshot.external_account_id)
            or message.sender.is_bot
            or message.sender.user_id == snapshot.external_account_id
        ):
            raise ClientError("unauthenticated")

    async def _connection(
        self, reader: AsyncSession, bot: object, message: InboundMessage
    ) -> tuple[ConnectionSnapshot, str]:
        connection = self.registry.resolve_by_handle(bot).snapshot
        presence = await find_presence(
            reader, connection.external_account_id, platform=connection.platform
        )
        if presence is None or not presence.enabled:
            raise ClientError("unauthenticated")
        if connection.presence_id is None:
            self.registry.bind_presence(
                platform=connection.platform,
                external_account_id=connection.external_account_id,
                presence_id=presence.id,
            )
            connection = self.registry.resolve_by_handle(bot).snapshot
        await self._require_proof(reader, connection, bot, message)
        return connection, presence.account_id

    async def _admit(
        self,
        reader: AsyncSession,
        bot: object,
        message: InboundMessage,
        limiter: SlidingWindowRateLimiter | None,
    ) -> _LinkSource | None:
        connection, receiver = await self._connection(reader, bot, message)
        account = message.sender.user_id
        space_id = None
        ingress = None
        if message.scope_type is ScopeType.GROUP:
            binding = await ingress_space_binding(
                reader, message.group_id or "", account, platform=connection.platform
            )
            if (
                binding is None
                or binding.status != "active"
                or not (await canonical_group_policy(reader, binding.space_id)).enabled
            ):
                return None
            space_id = binding.space_id
        elif message.ingress_key is not None:
            # The native chat/topic identifies a delivery, never a Person or command UUID.
            scope = message.scope(bot_user_id=connection.external_account_id)
            ingress = fingerprint(
                "client.link",
                receiver,
                [transport_namespace(scope), message.ingress_key],
            )
            await self.identities.receipts.require_new_delivery(reader, ingress)
        sender = await find_identity_binding(reader, account, platform=connection.platform)
        if sender is None:
            # Before first redemption there is no Person to charge.
            subject = f"{connection.platform}:{account}"
        else:
            if sender.status != "active":
                return None
            try:
                subject = await require_person(reader, sender.person_id)
            except ClientError:
                return None
        if limiter is not None:
            rate = await limiter.check(user_id=subject, group_id=space_id, category="command")
            if not rate.allowed:
                return None
        return _LinkSource(connection, sender.id if sender else None, ingress)

    async def _perform(
        self,
        bot: object,
        message: InboundMessage,
        limiter: SlidingWindowRateLimiter | None,
    ) -> str | None:
        code = pairing_argument(message)
        if code is None:
            return None
        account = message.sender.user_id
        async with self.identities.database.read_session() as reader:
            source = await self._admit(reader, bot, message, limiter)
            if source is None:
                return None
            if message.scope_type is ScopeType.GROUP:
                return "请在私聊中使用 /ai link。"
            if len(code.split()) > 1:
                return "用法：/ai link，或 /ai link <绑定码>。"
            platform = source.connection.platform
            prepared = None
            if code:
                prepared = await self.identities.prepare_account_claim(
                    code, platform=platform, account=account, session=reader
                )
        if prepared is not None:
            return await self._claim(bot, message, source, code, prepared)
        if source.binding_id is None:
            raise ClientError("unauthenticated")
        async with self.identities.database.immediate_session() as writer:
            await self._require_proof(writer, source.connection, bot, message)
            await self.identities.receipts.require_new_delivery(writer, source.ingress)
            result = await self.identities.issue_for_account(
                writer,
                platform=platform,
                account=account,
                binding_id=source.binding_id,
                message_id=message.native_message_id or "",
                ingress_fingerprint=source.ingress,
            )
        reply = f"绑定码：{result['code']}（10 分钟内有效，使用一次后失效）。"
        if self.public_url and result.get("code"):
            reply += "\n绑定链接：" + pairing_link(self.public_url, result["code"])
        return reply

    async def _claim(
        self,
        bot: object,
        message: InboundMessage,
        source: _LinkSource,
        code: str,
        prepared: AccountClaimPreparation,
    ) -> str:
        platform = source.connection.platform
        account = message.sender.user_id
        original_binding = prepared.old_binding
        while True:
            try:
                async with self.identities.database.immediate_session() as writer:
                    await self._require_proof(writer, source.connection, bot, message)
                    await self.identities.receipts.require_new_delivery(writer, source.ingress)
                    if original_binding is not None:
                        await require_person(writer, original_binding[1])
                    result = await self.identities.claim_account(
                        code,
                        platform=platform,
                        account=account,
                        display_name=message.sender.nickname,
                        message_id=message.native_message_id or "",
                        session=writer,
                        prepared=prepared,
                        ingress_fingerprint=source.ingress,
                    )
                    if result["merged"]:
                        return "身份已合并，原入口、会话和执行记录继续保留。"
                    return "账号已绑定到目标身份。"
            except CanonicalIdentityError as exc:
                if (
                    exc.category != "person_merge_preparation_changed"
                    or write_failure_committed(exc) is not False
                ):
                    raise
                async with self.identities.database.read_session() as reader:
                    await self.identities.receipts.require_new_delivery(reader, source.ingress)
                    prepared = await self.identities.prepare_account_claim(
                        code,
                        platform=platform,
                        account=account,
                        request_id=prepared.request_id,
                        session=reader,
                    )
                    if prepared.old_binding != original_binding:
                        raise ClientError("precondition_failed") from exc

    async def execute(
        self,
        bot: object,
        message: InboundMessage,
        *,
        limiter: SlidingWindowRateLimiter | None = None,
    ) -> str | None:
        """No chat row is created, including for a first contact redeeming a code."""
        if message.is_self_message or message.sender.is_bot:
            raise IgnoredBotMessage
        try:
            return await self._perform(bot, message, limiter)
        except RegistryClosed:
            return "当前连接尚未完成身份认证，无法绑定。"
        except ClientError:
            return "绑定码或当前身份不可用；码只可使用一次，过期后失效。"
        except CanonicalIdentityError as exc:
            if exc.category != "superuser_merge_direction":
                raise
            return (
                "当前账号的身份有超管资格，绑定码所属身份没有，不能把超管身份并入对方。"
                "请在超管一侧签发绑定码（私聊发送 /ai link 或在 App 中获取），"
                "再用另一个账号发送 /ai link <绑定码>。"
            )
