"""Native resource references and transport receipts, not another Work state machine."""

from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    cast,
    func,
    literal_column,
)
from sqlalchemy.orm import Mapped, mapped_column

from yuki.persistence.models import Base


class AgentInstanceModel(Base):
    __tablename__ = "external_agent_instances"
    __table_args__ = (UniqueConstraint("device_id", "local_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    device_id: Mapped[str] = mapped_column(
        ForeignKey("client_devices.id", ondelete="CASCADE"), index=True
    )
    local_id: Mapped[str] = mapped_column(Text)
    catalog_json: Mapped[str] = mapped_column(Text)


class AgentSessionModel(Base):
    __tablename__ = "external_agent_sessions"
    __table_args__ = (UniqueConstraint("instance_id", "native_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    instance_id: Mapped[str] = mapped_column(
        ForeignKey("external_agent_instances.id", ondelete="CASCADE"), index=True
    )
    native_id: Mapped[str] = mapped_column(Text)


class AgentExecutionModel(Base):
    """A native execution can exist before Yuki creates a supervision relationship."""

    __tablename__ = "external_agent_executions"
    __table_args__ = (UniqueConstraint("session_id", "native_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("external_agent_sessions.id", ondelete="CASCADE"), index=True
    )
    native_id: Mapped[str] = mapped_column(Text)


class AgentOperationModel(Base):
    """One original dispatch and its native receipt; Work owns business decisions."""

    __tablename__ = "external_agent_operations"
    __table_args__ = (
        Index("ix_external_agent_operations_session", "session_id", "action"),
        Index("ix_external_agent_operations_work", "work_id"),
        Index("ix_external_agent_operations_instance", "instance_id"),
        Index("ix_external_agent_operations_call", "issuer_work_id", "host_call_key"),
    )

    id: Mapped[str] = mapped_column(String(256), primary_key=True)
    instance_id: Mapped[str] = mapped_column(
        ForeignKey("external_agent_instances.id", ondelete="CASCADE")
    )
    session_id: Mapped[str | None] = mapped_column(
        ForeignKey("external_agent_sessions.id", ondelete="CASCADE"), nullable=True
    )
    actor_person_id: Mapped[str] = mapped_column(ForeignKey("persons.id", ondelete="CASCADE"))
    work_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # The caller can differ from both this record and its business parent.
    # Device/user-originated actions and legacy operations have no Host call.
    issuer_work_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    host_call_key: Mapped[str | None] = mapped_column(String(256), nullable=True)
    source_json: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(String(16))
    payload_hash: Mapped[str] = mapped_column(String(64))
    command_json: Mapped[str] = mapped_column(Text)
    run_id: Mapped[str | None] = mapped_column(String(36), unique=True, nullable=True)
    native_execution_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    detached_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# The native request number is scoped to its operation and connection. A
# deny-only callback without an operation is scoped to the original session.
ANSWER_OPERATION = func.json_extract(
    AgentOperationModel.command_json, literal_column("'$.arguments.operation_id'")
)
ANSWER_REQUEST = cast(
    func.json_extract(
        AgentOperationModel.command_json, literal_column("'$.arguments.native_request_id'")
    ),
    Text,
)
ANSWER_CONNECTION = func.json_extract(
    AgentOperationModel.command_json, literal_column("'$.arguments.connection_id'")
)
ANSWER_COMMAND = AgentOperationModel.action == literal_column("'respond'")
Index(
    "ix_external_agent_operations_answer",
    AgentOperationModel.instance_id,
    ANSWER_OPERATION,
    ANSWER_REQUEST,
    ANSWER_CONNECTION,
    AgentOperationModel.session_id,
    sqlite_where=ANSWER_COMMAND,
)
# The grant a grantee's operation went through (#865): an owner's view, stop, approvals
# and revocation find a grant's operations and live records by this index.
GRANT_OF = func.json_extract(AgentOperationModel.source_json, literal_column("'$.grant_id'"))
Index("ix_external_agent_operations_grant", GRANT_OF, AgentOperationModel.work_id)


class AgentReleaseModel(Base):
    """Immutable selection of targets, including an empty selection. Receipts stay on operations."""

    __tablename__ = "external_agent_releases"
    __table_args__ = (Index("ix_external_agent_releases_call", "issuer_work_id", "host_call_key"),)

    id: Mapped[str] = mapped_column(String(256), primary_key=True)
    work_id: Mapped[str] = mapped_column(ForeignKey("runtime_work.id", ondelete="CASCADE"))
    issuer_work_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    host_call_key: Mapped[str] = mapped_column(String(256))
    revision: Mapped[int] = mapped_column(Integer)
    targets_json: Mapped[str] = mapped_column(Text)


class AgentEventModel(Base):
    """Only important facts are durable; token deltas are not a second transcript."""

    __tablename__ = "external_agent_events"
    __table_args__ = (
        UniqueConstraint("device_id", "event_id"),
        Index("ix_external_agent_events_operation", "operation_id", "id"),
        Index("ix_external_agent_events_session", "instance_id", "native_session_id", "kind", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("client_devices.id", ondelete="CASCADE"))
    event_id: Mapped[str] = mapped_column(Text)
    operation_id: Mapped[str | None] = mapped_column(
        ForeignKey("external_agent_operations.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(32))
    payload_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Resolved at receipt (migration 0159 backfilled stored facts): session-level reads
    # such as unowned waits and observation timelines use the index, not JSON scans.
    instance_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    native_session_id: Mapped[str | None] = mapped_column(Text, nullable=True)


class AgentGrantModel(Base):
    """A device owner lets one Person start new delegations on one instance from one group.

    Only the right to open new delegations is granted. The owner keeps the device, the
    instance and its resource approvals; the published scope and environment are fixed
    at publication, so a changed environment or a revoked device never inherits it.
    """

    __tablename__ = "external_agent_grants"
    __table_args__ = (
        Index("ix_external_agent_grants_instance", "instance_id", "grantee_person_id"),
        Index("ix_external_agent_grants_grantee", "grantee_person_id", "space_binding_id"),
        Index("ix_external_agent_grants_owner", "owner_person_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    instance_id: Mapped[str] = mapped_column(
        ForeignKey("external_agent_instances.id", ondelete="CASCADE")
    )
    owner_person_id: Mapped[str] = mapped_column(ForeignKey("persons.id", ondelete="CASCADE"))
    grantee_person_id: Mapped[str] = mapped_column(ForeignKey("persons.id", ondelete="CASCADE"))
    space_binding_id: Mapped[str] = mapped_column(
        ForeignKey("space_bindings.id", ondelete="CASCADE")
    )
    label: Mapped[str] = mapped_column(Text)
    scope_json: Mapped[str] = mapped_column(Text)
    environment_json: Mapped[str] = mapped_column(Text)
    request_id: Mapped[str] = mapped_column(String(256), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoke_request_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
