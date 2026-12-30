"""Disposable post-commit wakeups. Authorization and facts belong to the reader."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

AGENT_PROGRESS = "agent-progress"
WORK = "work"
_DIRECTORY = ("agent-shares", "computer-access")
_CHANGE = "commit_changes"
_SAVEPOINTS = "commit_savepoints"
logger = logging.getLogger(__name__)
type Queue = asyncio.Queue[bool]


@dataclass(frozen=True, slots=True)
class StepChange:
    """The actual insertion or update of a tool effect in the committed writer."""

    inserted: bool
    updated: float


@dataclass(frozen=True, slots=True)
class _Work:
    identity: str
    people: set[str]
    step: StepChange | None
    details_only: bool


@dataclass
class _Changes:
    receipts: set[tuple[str | None, str | None, str]] = field(default_factory=set)
    works: list[_Work] = field(default_factory=list)
    entries: list[tuple[str, set[str]]] = field(default_factory=list)
    queued_scopes: set[str] = field(default_factory=set)
    result_owners: set[str] = field(default_factory=set)
    progress: set[str] | None = None
    callbacks: list[Callable[[], None]] = field(default_factory=list)
    projections: dict[object, Callable[[], None]] = field(default_factory=dict)
    scoped: bool = False
    progress_only: bool = True

    def agents(self, people: set[str], progress_only: bool) -> None:
        if self.progress is None:
            self.progress = set(people)
        else:
            self.progress.update(people)
        self.progress_only &= progress_only

    def include(self, child: "_Changes") -> None:
        self.projections.update(child.projections)
        self.receipts.update(child.receipts)
        self.works.extend(child.works)
        self.entries.extend(child.entries)
        self.queued_scopes.update(child.queued_scopes)
        self.result_owners.update(child.result_owners)
        if child.progress is not None:
            self.agents(child.progress, child.progress_only)
        # Only the outer owner can declare that the whole commit is scoped.


def _release(session: Session) -> None:
    """SQLAlchemy delivers after_commit before the successful savepoint is detached."""
    nested = session.get_nested_transaction()
    if nested is None:
        return
    pending: dict[SessionTransaction, _Changes] = session.info[_SAVEPOINTS]
    child = pending.pop(nested, None)
    if child is None:
        return
    if nested.parent is not None and nested.parent.nested:
        parent = pending.setdefault(nested.parent, _Changes())
    else:
        parent = session.info.setdefault(_CHANGE, _Changes())
    parent.include(child)


def _changes(session: AsyncSession) -> _Changes:
    nested = session.sync_session.get_nested_transaction()
    if nested is None:
        if _CHANGE not in session.info:
            session.info[_CHANGE] = _Changes()
        current: _Changes = session.info[_CHANGE]
        return current
    if _SAVEPOINTS not in session.info:
        session.info[_SAVEPOINTS] = {}
        event.listen(session.sync_session, "after_commit", _release)
    pending: dict[SessionTransaction, _Changes] = session.info[_SAVEPOINTS]
    return pending.setdefault(nested, _Changes())


def scope_commit(session: AsyncSession) -> None:
    """The transaction owner has accounted for all public effects of this write."""
    _changes(session).scoped = True


def after_commit(session: AsyncSession, owner: object, publish: Callable[[], None]) -> None:
    """Publish the last projection for each owner only after a confirmed outer commit."""
    _changes(session).projections[owner] = publish


def notify_only(session: AsyncSession, callback: Callable[[], None]) -> None:
    """Standalone writers with no other effects can replace general invalidation."""
    _changes(session).callbacks.append(callback)


def mark_queued(session: AsyncSession, conversation_id: str) -> None:
    _changes(session).queued_scopes.add(conversation_id)


def mark_run_results(session: AsyncSession, owners: set[str]) -> None:
    _changes(session).result_owners.update(owners)


def mark_work_change(
    session: AsyncSession,
    work_id: str,
    *,
    people: set[str],
    conversations: set[str],
    delivery: bool = False,
    step: StepChange | None = None,
    details_only: bool = False,
) -> None:
    changes = _changes(session)
    changes.works.append(_Work(work_id, people, step, details_only))
    if delivery:
        changes.receipts.update((entry, None, "delivery") for entry in conversations)


def mark_conversation_change(
    session: AsyncSession, conversation_id: str, *, people: set[str]
) -> None:
    _changes(session).entries.append((conversation_id, people))


def mark_agent_update(session: AsyncSession, people: set[str], *, progress_only: bool) -> None:
    _changes(session).agents(people, progress_only)


def directory_change(session: AsyncSession) -> None:
    """Only invalidate the two name pickers. Their GETs still resolve current membership."""
    for area in _DIRECTORY:
        mark_change(session, area)


def mark_change(
    session: AsyncSession, area: str, *, conversation: str | None = None, person: str | None = None
) -> None:
    """Invalidate a reader's projection only after the surrounding commit succeeds."""
    _changes(session).receipts.add((conversation, person, area))


@dataclass
class Updates:
    receipts: set[str] = field(default_factory=set)
    refresh: set[str] = field(default_factory=set)
    general: int = 0
    activity: set[str] = field(default_factory=set)
    works: set[str] = field(default_factory=set)
    steps: dict[str, list[StepChange]] = field(default_factory=dict)
    details: set[str] = field(default_factory=set)
    entries: set[str] = field(default_factory=set)
    computer: bool = False


@dataclass
class _Reader:
    conversations: set[str]
    people: set[str]
    pending: Updates = field(default_factory=Updates)
    generation: int = 0


def _follow(index: dict[str, set[Queue]], queue: Queue, old: set[str], current: set[str]) -> None:
    for identity in old - current:
        followers = index[identity]
        followers.remove(queue)
        if not followers:
            del index[identity]
    for identity in current - old:
        index.setdefault(identity, set()).add(queue)


class CommitHints:
    def __init__(self) -> None:
        self._closed = False
        self.on_work_ready: Callable[[set[str], set[str]], None] | None = None
        self.on_queue_released: Callable[[str], None] | None = None
        self._readers: dict[Queue, _Reader] = {}
        self._people: dict[str, set[Queue]] = {}
        self._activity: dict[str, set[Queue]] = {}
        self._control: set[Queue] = set()
        self._authority: set[Queue] = set()
        self.generation = 0
        self.general = 0
        self.subscribers: set[Queue] = set()

    @property
    def closed(self) -> bool:
        return self._closed

    def subscribe(self) -> Queue:
        queue: Queue = asyncio.Queue(64)
        if self._closed:
            queue.put_nowait(False)
        else:
            self.subscribers.add(queue)
        return queue

    def subscribe_authority(self) -> Queue:
        """A single pending request to recheck current authority, independent of SSE."""
        queue: Queue = asyncio.Queue(1)
        if self._closed:
            queue.put_nowait(False)
        else:
            self._authority.add(queue)
        return queue

    def unsubscribe(self, queue: Queue) -> None:
        self.subscribers.discard(queue)
        self._authority.discard(queue)
        self._control.discard(queue)
        if reader := self._readers.pop(queue, None):
            _follow(self._people, queue, reader.people, set())
            _follow(self._activity, queue, reader.conversations, set())

    def follow_receipts(self, queue: Queue, conversations: set[str], people: set[str]) -> set[str]:
        self._readers[queue] = _Reader(conversations, people)
        _follow(self._people, queue, set(), people)
        _follow(self._activity, queue, set(), conversations)
        return self._readers[queue].pending.receipts

    def follow_control(self, queue: Queue, privileged: bool) -> None:
        if privileged:
            self._control.add(queue)
        else:
            self._control.discard(queue)

    def follow_people(self, queue: Queue, people: set[str]) -> None:
        reader = self._readers[queue]
        _follow(self._people, queue, reader.people, people)
        reader.people = people

    def follow_activity(self, queue: Queue, conversations: set[str]) -> None:
        reader = self._readers[queue]
        _follow(self._activity, queue, reader.conversations, conversations)
        reader.conversations = conversations

    def rediscover(self, queue: Queue) -> None:
        """A new subscription may have missed activity while learning its entries."""
        self._readers[queue].pending.general += 1
        if queue.empty():
            self._wake(queue)

    def take(self, queue: Queue) -> tuple[int, Updates]:
        reader = self._readers[queue]
        updates, reader.pending = reader.pending, Updates()
        return reader.generation, updates

    def _for_people(self, people: set[str]) -> set[Queue]:
        return {q for person in people for q in self._people.get(person, ())}

    def _receivers(self, changes: _Changes) -> set[Queue]:
        targets = self._for_people(changes.progress) if changes.progress else set()
        for queue in targets:
            self._readers[queue].pending.refresh.add(AGENT_PROGRESS)
        for item in changes.works:
            for queue in self._for_people(item.people):
                pending = self._readers[queue].pending
                if item.details_only:
                    pending.details.add(item.identity)
                elif item.step is not None:
                    pending.steps.setdefault(item.identity, []).append(item.step)
                else:
                    pending.works.add(item.identity)
                targets.add(queue)
        for entry, people in changes.entries:
            readers = self._for_people(people)
            readers.update(self._activity.get(entry, ()))
            for queue in readers:
                self._readers[queue].pending.entries.add(entry)
            targets.update(readers)
        for conversation, person, area in changes.receipts:
            for queue in self._receipt_targets(conversation, person):
                self._readers[queue].pending.receipts.add(area)
                targets.add(queue)
        return targets

    def _receipt_targets(self, conversation: str | None, person: str | None) -> set[Queue]:
        if person is None and conversation is None:
            return set(self._readers)
        targets = set(self._people.get(person, ())) if person is not None else set()
        if conversation is not None:
            targets.update(self._activity.get(conversation, ()))
        return targets

    def committed(self, session: AsyncSession) -> None:
        changes: _Changes | None = session.info.get(_CHANGE)
        if changes is None:
            self.publish()
            return
        for publish in changes.projections.values():
            publish()
        if self.on_work_ready and (changes.queued_scopes or changes.result_owners):
            self.on_work_ready(changes.queued_scopes, changes.result_owners)
        mixed = bool(changes.receipts or changes.entries or changes.works)
        if changes.callbacks and not mixed and changes.progress is None:
            failed = False
            for notify in changes.callbacks:
                try:
                    notify()
                except Exception as exc:  # noqa: BLE001 - committed work must never be replayed
                    logger.error("commit_notification_failed error=%s", type(exc).__name__)
                    failed = True
            if failed:
                self.publish()
            return
        targets = self._receivers(changes)
        if changes.progress_only and (
            changes.scoped or (changes.progress is not None and not mixed)
        ):
            self.generation += 1
            for queue in targets:
                self._wake(queue)
        else:
            self.publish()

    def publish_activity(self, conversation_id: str | None) -> None:
        if conversation_id is not None:
            self.generation += 1
            for queue in tuple(self._activity.get(conversation_id, ())):
                self._readers[queue].pending.activity.add(conversation_id)
                self._wake(queue)

    def catalog_changed(self, affected: set[str]) -> None:
        self.generation += 1
        for queue in self._for_people(affected):
            pending = self._readers[queue].pending
            pending.receipts.update(_DIRECTORY)
            pending.refresh.add("catalog")
            self._wake(queue)

    def profile_changed(self, person: str) -> None:
        self.generation += 1
        for queue in tuple(self._people.get(person, ())):
            self._readers[queue].pending.refresh.add("me")
            self._wake(queue)

    def delivery_changed(self, conversation: str) -> None:
        self.generation += 1
        for queue in tuple(self._activity.get(conversation, ())):
            self._readers[queue].pending.receipts.add("delivery")
            self._wake(queue)

    def computer_changed(self, *, holders_only: bool = False, exclude: Queue | None = None) -> None:
        self.generation += 1
        for queue in tuple(self._control if holders_only else self.subscribers):
            if queue is not exclude:
                if reader := self._readers.get(queue):
                    reader.pending.computer = True
                self._wake(queue)

    def internal_commit(self) -> None:
        self.generation += 1

    def publish(self) -> None:
        for queue in self._authority:
            if queue.empty():
                queue.put_nowait(True)
        self.publish_personal()

    def publish_personal(self) -> None:
        """Includes a reader who subscribed between write preparation and commit."""
        self.generation += 1
        self.general = self.generation
        for queue in tuple(self.subscribers):
            if reader := self._readers.get(queue):
                reader.pending.general += 1
            self._wake(queue)

    def _wake(self, queue: Queue) -> None:
        if queue in self.subscribers:
            if queue.full():
                self._finish(queue)
            else:
                if reader := self._readers.get(queue):
                    reader.generation = self.generation
                queue.put_nowait(True)

    def close(self) -> None:
        self._closed = True
        for queue in tuple(self.subscribers | self._authority):
            self._finish(queue)

    def _finish(self, queue: Queue) -> None:
        self.unsubscribe(queue)
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait(False)
