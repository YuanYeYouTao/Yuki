"""Purpose-bound personal credentials, independent of chat and device transports."""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from yuki.persistence.models import Base

APP_PLATFORM = "app"
ACP_PLATFORM = "acp"
ACP_ACCOUNT_ID = "yuki-acp"


class ClientDeviceModel(Base):
    __tablename__ = "client_devices"
    __table_args__ = (Index("ix_client_devices_person", "person_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    person_id: Mapped[str] = mapped_column(ForeignKey("persons.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    purpose: Mapped[str] = mapped_column(String(16), default="chat", server_default="chat")
    label: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UpdateOfferModel(Base):
    """An installation explicitly offered by the paired installer, replaced on change."""

    __tablename__ = "client_update_offers"
    __table_args__ = (Index("ix_client_update_offers_device", "device_id"),)

    token: Mapped[str] = mapped_column(String(36), primary_key=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("client_devices.id", ondelete="CASCADE"))
    target: Mapped[dict[str, str | None]] = mapped_column(JSON)


class UpdateOperationModel(Base):
    """The original selection and its installer receipt outlive offers and chat devices."""

    __tablename__ = "client_update_operations"
    __table_args__ = (
        Index("ix_client_update_operations_token", "token", "status"),
        Index("ix_client_update_operations_device", "device_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(36), unique=True)
    person_id: Mapped[str] = mapped_column(ForeignKey("persons.id", ondelete="CASCADE"))
    device_id: Mapped[str | None] = mapped_column(String(36))
    token: Mapped[str] = mapped_column(Text)
    target: Mapped[dict[str, str | None]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16))
    detail: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UpdateSelectionModel(Base):
    """Distinct user requests can refer to the same installation in progress."""

    __tablename__ = "client_update_selections"
    __table_args__ = (
        UniqueConstraint(
            "person_id", "request_id", "operation_id", name="uq_client_update_selection"
        ),
        Index("ix_client_update_selections_person", "person_id", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[str] = mapped_column(Text)
    person_id: Mapped[str] = mapped_column(ForeignKey("persons.id", ondelete="CASCADE"))
    trigger_event_id: Mapped[int | None]
    operation_id: Mapped[str] = mapped_column(
        ForeignKey("client_update_operations.operation_id", ondelete="CASCADE")
    )


class ClientDeviceGrantModel(Base):
    """One ability of a paired computer that its owner opened to one other Person."""

    __tablename__ = "client_device_grants"
    __table_args__ = (
        Index("ix_client_device_grants_device", "device_id"),
        Index("ix_client_device_grants_owner", "owner_person_id"),
        Index("ix_client_device_grants_grantee", "grantee_person_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("client_devices.id", ondelete="CASCADE"))
    owner_person_id: Mapped[str] = mapped_column(ForeignKey("persons.id", ondelete="CASCADE"))
    grantee_person_id: Mapped[str] = mapped_column(ForeignKey("persons.id", ondelete="CASCADE"))
    access: Mapped[str] = mapped_column(String(32))
    label: Mapped[str] = mapped_column(Text)
    request_id: Mapped[str] = mapped_column(String(256), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoke_request_id: Mapped[str | None] = mapped_column(String(256), nullable=True)


class ClientLinkCodeModel(Base):
    __tablename__ = "client_link_codes"
    __table_args__ = (Index("ix_client_link_codes_expiry", "expires_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    purpose: Mapped[str] = mapped_column(String(16), default="chat", server_default="chat")
    person_id: Mapped[str] = mapped_column(ForeignKey("persons.id", ondelete="CASCADE"))
    issuer_principal_id: Mapped[str] = mapped_column(String(36))
    issuer_source: Mapped[str] = mapped_column(String(32))
    source_binding_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
