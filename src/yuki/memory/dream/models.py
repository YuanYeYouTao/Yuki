"""Stable contracts for Memory Dream planning, model decisions, and observability."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from yuki.time.formatting import stored_utc


class DreamRunMode(StrEnum):
    FULL = "full"
    INCREMENTAL = "incremental"


class DreamRunStatus(StrEnum):
    PLANNED = "planned"
    RUNNING = "running"
    PARTIAL_FAILED = "partial_failed"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    ROLLING_BACK = "rolling_back"
    ROLLED_BACK = "rolled_back"


class DreamStep(StrEnum):
    """What one request of a night does with its cluster."""

    DISTILL = "distill"  # read one conversation's new episodes for lasting facts
    ORGANIZE = "organize"  # consolidate similar facts of one owner


class DreamClusterStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    STALE = "stale"
    SKIPPED = "skipped"
    ROLLED_BACK = "rolled_back"


class DreamOperationType(StrEnum):
    KEEP = "keep"
    MERGE = "merge"
    SYNTHESIZE = "synthesize"
    RECOMPOSE = "recompose"
    CONTEST = "contest"
    RESOLVE = "resolve"


class DreamOperationStatus(StrEnum):
    PROCESSING = "processing"
    COMMITTED = "committed"
    ROLLED_BACK = "rolled_back"


class _DreamModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DreamEvidenceInput(_DreamModel):
    occurred_at: datetime | None = None
    relation: str
    excerpt: str


class DreamMemoryInput(_DreamModel):
    ref: str = Field(pattern=r"^memory_[1-9]\d*$")
    kind: str
    category: str
    memory_key: str
    content: str
    importance: int = Field(ge=1, le=5)
    confidence: float = Field(ge=0, le=1)
    source_type: str
    authority: str
    status: str
    conflict_state: str
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    evidence: tuple[DreamEvidenceInput, ...] = ()


class DreamInput(_DreamModel):
    scope_type: str
    subject_user_id: str | None = None
    group_id: str | None = None
    visibility_type: str | None = None
    visibility_user_id: str | None = None
    visibility_group_id: str | None = None
    kind: str
    memories: tuple[DreamMemoryInput, ...] = Field(min_length=1)


class DreamRecomposeOutput(_DreamModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    focus: str | None = None
    source_refs: tuple[str, ...] = Field(min_length=1)
    content: str = Field(min_length=1)
    importance: int = Field(ge=1, le=5)

    @field_validator("focus")
    @classmethod
    def _title(cls, value: str | None) -> str | None:
        return (value or "").strip() or None

    @field_validator("source_refs")
    @classmethod
    def _unique_sources(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(value))


class DreamAction(_DreamModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    operation: DreamOperationType
    source_refs: tuple[str, ...] = Field(min_length=1)
    anchor_ref: str | None = None
    content: str | None = Field(default=None)
    importance: int | None = Field(default=None, ge=1, le=5)
    outputs: tuple[DreamRecomposeOutput, ...] = Field(default=())

    @field_validator("source_refs")
    @classmethod
    def _unique_sources(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(value))

    @property
    def consumed_source_refs(self) -> set[str]:
        if self.operation is DreamOperationType.RECOMPOSE:
            return {ref for output in self.outputs for ref in output.source_refs}
        return set(self.source_refs)

    @model_validator(mode="after")
    def _shape(self) -> DreamAction:
        if self.operation in {
            DreamOperationType.MERGE,
            DreamOperationType.RESOLVE,
        }:
            if self.anchor_ref not in self.source_refs:
                raise ValueError("dream anchor must be one of the source refs")
        if self.operation is DreamOperationType.RECOMPOSE:
            if not self.outputs:
                raise ValueError("dream recompose requires one or more outputs")
            sources = set(self.source_refs)
            if any(not set(output.source_refs).issubset(sources) for output in self.outputs):
                raise ValueError("dream recompose output referenced a source outside the action")
        elif self.outputs:
            raise ValueError("only dream recompose may emit multiple outputs")
        elif self.operation is DreamOperationType.SYNTHESIZE:
            if self.content is None or not self.content.strip():
                raise ValueError("dream synthesis requires content")
        return self


class DreamOutput(_DreamModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    actions: tuple[DreamAction, ...] = Field(default=())

    @model_validator(mode="after")
    def _disjoint(self) -> DreamOutput:
        used: set[str] = set()
        for action in self.actions:
            overlap = used.intersection(action.consumed_source_refs)
            if overlap:
                raise ValueError("dream actions must use disjoint source refs")
            used.update(action.consumed_source_refs)
        return self


class DistilledMemory(_DreamModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    subject: str = Field(description="person_N、group 或 self。")
    kind: Literal["fact", "preference"]
    content: str = Field(min_length=1)
    evidence: tuple[str, ...] = Field(default=(), description="直接说明这件事的 event_N。")
    updates: str | None = Field(default=None, description="要更新的 memory_N；新写一条时省略。")
    this_group_only: bool = False
    importance: int = Field(default=3, ge=1, le=5)


class DistillOutput(_DreamModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    memories: tuple[DistilledMemory, ...] = ()


class DistillTarget(_DreamModel):
    """One remembered fact as the request showed it."""

    fact_id: int
    signature: str
    subject: str


class DistillRefs(_DreamModel):
    """The episodes of one request and what its aliases mean."""

    episode_ids: tuple[int, ...]
    events: dict[str, int] = Field(default_factory=dict)
    people: dict[str, str] = Field(default_factory=dict)
    memories: dict[str, DistillTarget] = Field(default_factory=dict)


class PaidDistillation(_DreamModel):
    """One paid output, stored with its aliases so that a restart can still write it."""

    output: DistillOutput
    refs: DistillRefs


class DreamPlanStatistics(_DreamModel):
    eligible_facts: int = Field(ge=0)
    ready_facts: int = Field(ge=0)
    missing_embeddings: int = Field(ge=0)
    ambiguous_bot_facts: int = Field(ge=0)
    partitions: int = Field(ge=0)
    candidate_clusters: int = Field(ge=0)
    isolated_facts: int = Field(ge=0)
    estimated_model_calls: int = Field(ge=0)
    budget_deferred_clusters: int = Field(default=0, ge=0)
    distill_clusters: int = Field(default=0, ge=0)


class DreamRun(_DreamModel):
    public_id: str
    mode: DreamRunMode
    status: DreamRunStatus
    scheduled_slot: str | None = None
    snapshot_max_fact_id: int = Field(ge=0)
    snapshot_created_at: datetime
    statistics: DreamPlanStatistics
    organize_planned: bool = True
    model_calls: int = Field(ge=0)
    completed_clusters: int = Field(ge=0)
    failed_clusters: int = Field(ge=0)
    stale_clusters: int | None = Field(default=None, ge=0)
    error_category: str | None = None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    published_at: datetime | None = None
    cancelled_at: datetime | None = None
    rolled_back_at: datetime | None = None

    @field_validator(
        "snapshot_created_at",
        "created_at",
        "updated_at",
        "started_at",
        "completed_at",
        "published_at",
        "cancelled_at",
        "rolled_back_at",
        mode="after",
    )
    @classmethod
    def _utc(cls, value: datetime | None) -> datetime | None:
        return None if value is None else stored_utc(value)


class DreamCluster(_DreamModel):
    id: int = Field(gt=0)
    run_id: int = Field(gt=0)
    cluster_key: str
    partition_key: str
    bot_user_id: str
    kind: str
    step: DreamStep = DreamStep.ORGANIZE
    status: DreamClusterStatus
    fact_ids: tuple[int, ...] = Field(min_length=1)
    fingerprint: str
    attempts: int = Field(ge=0)
    model_calls: int = Field(ge=0)
    operation_count: int = Field(ge=0)
    error_category: str | None = None


class DreamOperationSummary(_DreamModel):
    public_id: str
    cluster_id: int = Field(gt=0)
    operation: DreamOperationType
    status: DreamOperationStatus
    source_fact_ids: tuple[int, ...]
    anchor_fact_id: int | None = None
    output_fact_id: int | None = None
    output_fact_ids: tuple[int, ...] = ()


class DreamRunPage(_DreamModel):
    clusters: tuple[DreamCluster, ...]
    operations: tuple[DreamOperationSummary, ...]


class DreamClusterPreview(_DreamModel):
    preview_public_id: str | None = None
    run_public_id: str
    cluster_id: int = Field(gt=0)
    fact_ids: tuple[int, ...]
    source_characters: int = Field(ge=0)
    output_characters: int = Field(ge=0)
    compression_ratio: float = Field(ge=0)
    actions: tuple[DreamAction, ...]


class DreamHealth(_DreamModel):
    enabled: bool
    running: bool
    active_run_id: str | None = None
    pending_clusters: int = Field(ge=0, description="Pending clusters on running runs.")
    planned_clusters: int = Field(default=0, ge=0)
    failed_clusters: int = Field(ge=0)
    last_failure_id: str | None = None
    last_completed_at: datetime | None = None
    last_error_category: str | None = None
    preview_ready: int = Field(default=0, ge=0)
    preview_stale: int = Field(default=0, ge=0)

    compaction_pending: int = Field(default=0, ge=0)
    compaction_completed: int = Field(default=0, ge=0)
    compaction_skipped: int = Field(default=0, ge=0)
    compaction_failed: int = Field(default=0, ge=0)
    compaction_evidence_before: int = Field(default=0, ge=0)
    compaction_evidence_after: int = Field(default=0, ge=0)
    compaction_last_error_category: str | None = None

    unreviewed_facts: int = Field(
        default=0,
        ge=0,
        description=(
            "Active or contested facts without a Dream checkpoint, or whose checkpoint "
            "signature changed (the incremental plan's definition of changed)."
        ),
    )
    undistilled_episodes: int = Field(
        default=0,
        ge=0,
        description="Episodes not yet read for lasting facts and preferences.",
    )

    resident_pending_owners: int = Field(
        default=0,
        ge=0,
        description=(
            "Group core sets and person profiles due for the selection step and not yet processed."
        ),
    )
    resident_oldest_pending_at: datetime | None = Field(
        default=None,
        description=(
            "Oldest pending time: a core set's oldest unconsidered candidate, a profile's "
            "last attempt or else its oldest available fact."
        ),
    )


@dataclass(frozen=True, slots=True)
class DreamMutationResult:
    operation_id: int
    output_fact_ids: tuple[int, ...]
    added_evidence_ids: tuple[int, ...]
    added_relation_ids: tuple[int, ...]
    changed: bool

    @property
    def output_fact_id(self) -> int | None:
        return self.output_fact_ids[0] if self.output_fact_ids else None
