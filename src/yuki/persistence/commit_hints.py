"""Disposable post-commit wakeups; no facts, retries, or durable event log."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

AGENT_PROGRESS = "agent-progress"
_DIRECTORY = ("agent-shares", "computer-access")
_CHANGE = "receipt_areas"
_NOTIFY = "commit_notification"


def notify_only(session: AsyncSession, callback: Callable[[], None]) -> None:
    """A standalone writer knows its only effect. Mixed writes keep full invalidation."""
    session.info[_NOTIFY] = callback


def mark_agent_update(session: AsyncSession, people: set[str], *, progress_only: bool) -> None:
    """An operation can change outside the active-roots snapshot, even with receipts."""
    session.info[AGENT_PROGRESS] = (people, progress_only)


def directory_change(session: AsyncSession) -> None:
    """Only invalidate the two name pickers. Their GETs still resolve current membership."""
    for area in _DIRECTORY:
        mark_change(session, area)


def mark_change(
    session: AsyncSession, area: str, *, conversation: str | None = None, person: str | None = None
) -> None:
    """Invalidate a reader's projection only after the surrounding commit succeeds."""
    session.info.setdefault(_CHANGE, set()).add((conversation, person, area))


@dataclass
class _Reader:
    conversations: set[str]
    people: set[str]
    receipts: set[str] = field(default_factory=set)
    # None is the old, unscoped refresh. Activity alone has no other side effects.
    refresh: set[str | None] = field(default_factory=set)


class CommitHints:
    def __init__(self) -> None:
        self._closed = False
        self._readers: dict[asyncio.Queue[bool], _Reader] = {}
        self._people: dict[str, set[asyncio.Queue[bool]]] = {}
        # Counts publishes; a read started after generation N saw every change hinted by N.
        self.generation = 0
        self.subscribers: set[asyncio.Queue[bool]] = set()
        self._activity: dict[str, set[asyncio.Queue[bool]]] = {}

    def subscribe(self) -> asyncio.Queue[bool]:
        queue: asyncio.Queue[bool] = asyncio.Queue(64)
        if self._closed:
            queue.put_nowait(False)
        else:
            self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[bool]) -> None:
        self.subscribers.discard(queue)
        if reader := self._readers.pop(queue, None):
            self._index_people(queue, reader.people, set())

    def follow_receipts(
        self, queue: asyncio.Queue[bool], conversations: set[str], people: set[str]
    ) -> set[str]:
        reader = _Reader(conversations, people)
        self._readers[queue] = reader
        self._index_people(queue, set(), people)
        return reader.receipts

    def _index_people(
        self, queue: asyncio.Queue[bool], previous: set[str], current: set[str]
    ) -> None:
        for person in previous - current:
            subscribers = self._people[person]
            subscribers.remove(queue)
            if not subscribers:
                del self._people[person]
        for person in current - previous:
            self._people.setdefault(person, set()).add(queue)

    def follow_people(self, queue: asyncio.Queue[bool], people: set[str]) -> None:
        if reader := self._readers.get(queue):
            self._index_people(queue, reader.people, people)
            reader.people = people

    def take_refresh(self, queue: asyncio.Queue[bool]) -> set[str | None]:
        reader = self._readers[queue]
        refresh, reader.refresh = reader.refresh, set()
        return refresh

    def committed(self, session: AsyncSession) -> None:
        changes = session.info.get(_CHANGE)
        if update := session.info.get(AGENT_PROGRESS):
            people, progress_only = update
            targets = {q for person in people for q in self._people.get(person, ())}
            for queue in targets:
                self._readers[queue].refresh.add(AGENT_PROGRESS)
            # A mixed commit keeps the audience above, but shares the one wakeup below.
            if progress_only and not changes:
                self.generation += 1
                for queue in targets:
                    self._wake(queue)
                return
        if not changes and (notify := session.info.get(_NOTIFY)):
            notify()
            return
        if changes:
            for reader in self._readers.values():
                reader.receipts.update(
                    area
                    for conversation, person, area in changes
                    if (conversation is None and person is None)
                    or conversation in reader.conversations
                    or person in reader.people
                )
        self.publish()

    def follow_activity(
        self, queue: asyncio.Queue[bool], previous: set[str], current: set[str]
    ) -> None:
        """Activity is projected only for the conversations in this stream's snapshot."""
        for identity in previous - current:
            followers = self._activity[identity]
            followers.remove(queue)
            if not followers:
                del self._activity[identity]
        for identity in current - previous:
            self._activity.setdefault(identity, set()).add(queue)

    def publish_activity(self, conversation_id: str | None) -> None:
        if conversation_id is not None:
            self.generation += 1
            for queue in tuple(self._activity.get(conversation_id, ())):
                self._wake(queue)

    def catalog_changed(self, affected: set[str]) -> None:
        # The picker and received grants show the availability of this computer.
        self.generation += 1
        for queue in {q for person in affected for q in self._people.get(person, ())}:
            reader = self._readers[queue]
            reader.receipts.update(_DIRECTORY)
            reader.refresh.add("catalog")
            self._wake(queue)

    def profile_changed(self, person: str) -> None:
        self.generation += 1
        for queue in tuple(self._people.get(person, ())):
            self._readers[queue].refresh.add("me")
            self._wake(queue)

    def delivery_changed(self, conversation: str) -> None:
        """A standalone receipt has no side effects on other projections."""
        self.generation += 1
        for queue in tuple(self._activity.get(conversation, ())):
            if reader := self._readers.get(queue):
                reader.receipts.add("delivery")
                self._wake(queue)

    def internal_commit(self) -> None:
        """Internal writes advance maintenance without changing personal views."""
        self.generation += 1

    def publish(self) -> None:
        self.generation += 1
        for queue in tuple(self.subscribers):
            if reader := self._readers.get(queue):
                reader.refresh.add(None)
            self._wake(queue)

    def _wake(self, queue: asyncio.Queue[bool]) -> None:
        if queue in self.subscribers:
            if queue.full():
                # A lost final hint must disconnect even if no later commit occurs.
                self._finish(queue)
            else:
                queue.put_nowait(True)

    def close(self) -> None:
        """End current subscriptions and any still entering during HTTP shutdown."""
        self._closed = True
        for queue in tuple(self.subscribers):
            self._finish(queue)

    def _finish(self, queue: asyncio.Queue[bool]) -> None:
        self.unsubscribe(queue)
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait(False)
