"""Typed public projections; retained extension fields never disappear on serialization."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class PublicProjection(BaseModel):
    model_config = ConfigDict(extra="allow")
    __pydantic_extra__: dict[str, JsonValue] = Field(init=False)


class Device(PublicProjection):
    device_id: str
    purpose: Literal["chat", "connector"]
    label: str
    created_at: datetime
    revoked_at: datetime | None


class Binding(PublicProjection):
    binding_id: str
    platform: str
    display_name: str
    status: str
    source_person_id: str


class Me(PublicProjection):
    person_id: str
    is_superuser: bool
    source_person_id: str
    request_person_id: str
    request_conversation_id: str | None
    request_scope: str
    platform: str
    presence_id: str
    thread_id: str | None
    binding_id: str
    display_name: str
    conversation_id: str
    bindings: list[Binding]
    devices: list[Device]


class Conversation(PublicProjection):
    conversation_id: str
    binding_id: str
    platform: str
    display_name: str
    status: str
    generation: int
    latest_event_id: int
    revision: int


class WorkSource(PublicProjection):
    conversation_id: str
    kind: str
    binding_id: str | None
    platform: str | None
    display_name: str
    space_id: str | None


class WorkBudget(PublicProjection):
    root_id: str
    models: int
    model_limit: int | None
    tools: int
    tool_limit: int | None


class Artifact(PublicProjection):
    artifact_id: str
    version: str | None = None
    filename: str | None = None
    name: str | None = None
    size: int | None = None
    mime_type: str | None = None


class WorkResult(PublicProjection):
    event_id: int
    conversation_id: str
    text: str
    artifacts: list[Artifact]


class TimeDueCondition(BaseModel):
    kind: Literal["time_due"]
    due_at: str


class ConversationCondition(BaseModel):
    kind: Literal["conversation"]


class QuestionCondition(BaseModel):
    kind: Literal["question"]


class SpaceCondition(BaseModel):
    kind: Literal["space"]


class PluginEventCondition(BaseModel):
    kind: Literal["plugin_event"]
    plugin_id: str
    event_type: str


class OwnedRunCondition(BaseModel):
    kind: Literal["owned_run"]
    run_kind: Literal["terminal", "acp", "help_request", "wait_control", "other"]


WaitCondition = Annotated[
    TimeDueCondition
    | ConversationCondition
    | QuestionCondition
    | SpaceCondition
    | PluginEventCondition
    | OwnedRunCondition,
    Field(discriminator="kind"),
]


class WorkWait(BaseModel):
    mode: Literal["any", "all"]
    since: str
    deadline_at: str | None
    conditions: list[WaitCondition]


class NativeRequest(PublicProjection):
    permission_id: str
    kind: str
    operation_id: str | None = None
    received_at: str | None = None
    # "yuki_or_user": the owner (Yuki or the device's person) may answer;
    # "native_terminal": an observed session's request, handled in the terminal only.
    answer_at: str


class DelegationExecutor(PublicProjection):
    device_id: str | None = None
    agent: str | None = None
    label: str | None = None
    session: str | None = None


class Delegation(PublicProjection):
    """A Work executed by a native agent on a device (Client API 14)."""

    id: str
    executor: DelegationExecutor
    relationship: str
    state: str
    status_line: str
    pending: list[NativeRequest]
    last_event_at: str | None = None


class WorkMove(PublicProjection):
    id: str
    work_id: str
    conversation_id: str
    generation: int
    previous_id: str | None
    replay: bool | None = None


class Work(PublicProjection):
    move: WorkMove | None = None
    work_id: str
    conversation_id: str
    generation: int
    state: str
    revision: int
    goal: str
    source: WorkSource
    result_delivery: WorkSource
    waiting_kind: str | None
    waiting_question: WorkResult | None
    child_count: int
    budget: WorkBudget
    results: list[WorkResult]
    updated_at: float
    trigger_event_id: int | None = None
    admission: str | None = None
    reason: str | None = None
    step_count: int | None = None
    steps_token: str | None = None
    wait: WorkWait | None = None
    help_requested: bool | None = None
    parent_work_id: str | None = None
    delegation: Delegation | None = None


class Home(PublicProjection):
    main: Conversation
    entries: list[Conversation]
    works: list[Work]
    snapshot_at: str


class Attachment(PublicProjection):
    attachment_index: int
    segment_index: int
    kind: str
    media_id: str | None = None
    artifact_id: str | None = None
    version: str | None = None
    filename: str | None = None
    name: str | None = None
    mime_type: str | None = None
    size: int | None = None
    sticker: bool = False


class Transcript(PublicProjection):
    segment_index: int
    text: str
    source: str


class Interaction(BaseModel):
    action: Literal["poke", "react"]
    event_id: int | None = None
    emoji: str | None = None


class Event(PublicProjection):
    interaction: Interaction | None = None
    sender_display_name: str | None = None
    id: int
    event_id: int
    conversation_id: str
    event_kind: str
    origin: str
    direction: str
    text: str
    content: str
    binding_id: str
    platform: str
    author_kind: str
    author_person_id: str | None
    attachments: list[Attachment]
    asr: list[Transcript]
    observed_at: str
    occurred_at: str | None
    created_at: str
    work_ids: list[str] = Field(default_factory=list)
    work_card_revisions: dict[str, int] = Field(default_factory=dict)


class EventWorkCard(BaseModel):
    work_id: str
    root_id: str
    state: str
    revision: int
    goal: str
    updated_at: float
    source: WorkSource
    wait: WorkWait | None
    delegation_state: str | None
    question: str | None
    artifacts: list[Artifact]


class Events(PublicProjection):
    work_cards: dict[str, EventWorkCard] = Field(default_factory=dict)
    generation: int
    revision: int
    items: list[Event]
    has_more: bool
    next_after: int
    next_before: int | None
    latest_event_id: int


class ActivitySource(PublicProjection):
    origin: str
    started_at: str
    kind: str


class Activity(PublicProjection):
    conversation_id: str
    evidence: str
    sources: list[ActivitySource]
    step_kind: str | None
    revision: int


class MessageReceipt(PublicProjection):
    event_id: int
    conversation_id: str
    replay: bool


class InputReceipt(PublicProjection):
    event_id: int
    input_id: int
    replay: bool


class UploadReceipt(PublicProjection):
    media_id: str
    sha256: str
    size: int
    filename: str
    kind: str
    expires_at: float
    replay: bool | None = None


class PairReceipt(PublicProjection):
    device_id: str
    token: str


class LinkCodeReceipt(PublicProjection):
    code_id: str
    code: str | None
    expires_at: str
    purpose: Literal["chat", "connector"]
    request_id: str | None = None
    replay: bool | None = None


class TurnState(PublicProjection):
    state: Literal["running", "ended", "unknown"]
    outcome: str | None
    error_category: str | None = None


class LinkedWork(PublicProjection):
    work_id: str
    state: str
    revision: int
    reason: str | None
    active: bool


class DeliveryPart(PublicProjection):
    index: int
    status: Literal["succeeded", "failed", "uncertain", "not_sent"]
    event_id: int | None = None
    conversation_id: str | None = None


class DeliveryPlan(PublicProjection):
    total: int | None = None
    parts: list[DeliveryPart]


class RequestReceipt(PublicProjection):
    found: bool
    operation_kind: str | None = None
    target: str | None = None
    payload_hash: str | None = None
    result: dict[str, JsonValue] | None = None
    event_id: int | None = None
    conversation_id: str | None = None
    problem_code: str | None = None
    problem: dict[str, JsonValue] | None = None
    state: str | None = None
    status: str | None = None
    turn: TurnState | None = None
    work: LinkedWork | None = None
    works: list[LinkedWork] | None = None
    input_disposition: str | None = None
    result_event_ids: list[int] | None = None
    deliveries: list[DeliveryPlan] | None = None


class NativeSession(PublicProjection):
    id: str
    title: str | None = None
    label: str | None = None
    status: str | None = None
    cwd: str | None = None


class NativeSessions(PublicProjection):
    instance_id: str
    sessions: list[NativeSession] | None = None
    next_cursor: str | None = None
    error: str | None = None
    executed: bool | None = None


class NativeEvent(PublicProjection):
    cursor: int
    kind: str
    permission_id: str | None = None
    payload: dict[str, JsonValue] | None = None


class NativeOperation(PublicProjection):
    operation_id: str
    work_id: str | None = None
    action: str | None = None
    instance_id: str
    session_id: str | None = None
    execution_id: str | None = None
    run_id: str | None = None
    status: str | None = None
    pending: bool | None = None
    admitted: bool | None = None
    uncertain: bool | None = None
    events: list[NativeEvent] | None = None
    next_cursor: int | None = None


class NativeOperations(PublicProjection):
    items: list[NativeOperation]
    next_cursor: str | None


class NativeDevice(PublicProjection):
    id: str
    label: str
    online: bool
    device_capabilities: dict[str, JsonValue] | None = None


class TerminalRun(PublicProjection):
    request_id: str
    run_id: str
    device_id: str
    command: str | None = None
    cwd: str | None = None
    status: str
    pending: bool
    uncertain: bool | None = None
    exit_code: int | None = None
    output: str | None = None
    next_cursor: int | None = None
    output_lost: bool | None = None
    output_unavailable: bool | None = None
    observation_error: str | None = None
    completion: dict[str, JsonValue] | None = None


class TerminalRuns(PublicProjection):
    items: list[TerminalRun]
    next_cursor: str | None


class TerminalControl(PublicProjection):
    request_id: str
    run_id: str
    status: str | None = None
    pending: bool | None = None
    uncertain: bool | None = None


class NativeInstance(PublicProjection):
    id: str
    local_id: str
    device_id: str
    online: bool
    label: str | None = None
    driver: str | None = None
    capabilities: list[str] | None = None
    status: str | None = None
    error_type: str | None = None


class NativeDirectory(PublicProjection):
    min_connector_protocol: int
    connector_protocol: int
    devices: list[NativeDevice]
    instances: list[NativeInstance]


class WorkCancelReceipt(PublicProjection):
    work_id: str
    state: str
    revision: int
    replay: bool


AnswerSettlement = Literal["in_flight", "submitted", "resolved", "failed", "unknown"]


class AnswerReceipt(PublicProjection):
    settlement: AnswerSettlement


class NativeAnswerReceipt(PublicProjection):
    settlement: AnswerSettlement | None = None
    work_id: str
    permission_id: str
    operation_id: str
    status: str
    replay: bool = False


class DelegationPage(PublicProjection):
    delegations: list[Work]


# ---- agent instances granted to other Persons (Client API 19) -----------------------


class AgentSharePerson(PublicProjection):
    person_id: str
    name: str | None


class AgentShareOperation(PublicProjection):
    """A run on the owner's instance: its receipt only, never the brief."""

    operation_id: str
    action: str
    created_at: str
    pending: bool | None
    status: str | None
    executed: bool | None
    detached: bool


class AgentShareBase(PublicProjection):
    id: str
    label: str
    # The granted instance's driver (codex, claude or an ACP agent).
    driver: str | None
    state: Literal["active", "revoked", "device_revoked", "instance_removed"]
    created_at: str
    revoked_at: str | None


class PublishedAgentShare(AgentShareBase):
    instance_id: str
    grantee: AgentSharePerson
    operations: list[AgentShareOperation]


class ReceivedAgentShare(AgentShareBase):
    provider: str | None


class ShareableDevice(PublicProjection):
    id: str
    label: str


class ShareableInstance(PublicProjection):
    """A configured instance on one of my connectors; any of them can be granted."""

    instance_id: str
    label: str | None
    driver: str | None
    device: ShareableDevice


class AgentShareOverview(PublicProjection):
    published: list[PublishedAgentShare]
    received: list[ReceivedAgentShare]
    instances: list[ShareableInstance]
    # People seen in the same groups as me, for the picker; any enabled Person can be
    # granted, and a grant is not tied to any group.
    candidates: list[AgentSharePerson]


# ---- computers opened to other Persons (Client API 20) -------------------------------


class ComputerAccessBase(PublicProjection):
    id: str
    label: str
    # What the grantee may do there; one grant opens one ability.
    access: Literal["receive_files"]
    state: Literal["active", "revoked", "device_revoked"]
    created_at: str
    revoked_at: str | None


class PublishedComputerAccess(ComputerAccessBase):
    device: ShareableDevice
    grantee: AgentSharePerson


class ReceivedComputerAccess(ComputerAccessBase):
    provider: str | None


class ComputerAccessOverview(PublicProjection):
    published: list[PublishedComputerAccess]
    received: list[ReceivedComputerAccess]
    # My own paired computers; any of them can be opened.
    computers: list[ShareableDevice]
    # The same picker as for agents: people seen in the same groups as me.
    candidates: list[AgentSharePerson]


class AgentShareStopReceipt(PublicProjection):
    """A native cancel was requested; what happened is the original run's receipt."""

    operation_id: str
    cancel_operation_id: str | None
    status: str | None
    error: JsonValue = None


class AgentShareAnswerReceipt(PublicProjection):
    settlement: AnswerSettlement | None = None
    permission_id: str
    operation_id: str
    status: str
    error: JsonValue = None


class AgentShareRevocation(PublishedAgentShare):
    told_records: int
    denied: list[AgentShareAnswerReceipt]
    stopped: list[AgentShareStopReceipt]


class AgentShareStop(PublicProjection):
    grant_id: str
    stopped: list[AgentShareStopReceipt]


class AgentShareRequest(PublicProjection):
    """A resource approval on a grantee's run on my instance: only what the decision needs."""

    permission_id: str
    grant_id: str
    grant_label: str
    grantee: str | None
    # An approval is always raised by one of the grantee's operations.
    operation_id: str
    tool: str | None
    native_method: str | None = None
    # The native request and its own options as the connector sent them (may be null).
    request: JsonValue
    options: JsonValue
    received_at: str


class AgentShareRequests(PublicProjection):
    requests: list[AgentShareRequest]
