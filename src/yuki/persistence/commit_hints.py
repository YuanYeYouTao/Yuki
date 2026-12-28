"""Disposable post-commit wakeups; no facts, retries, or durable event log."""

import asyncio


class CommitHints:
    def __init__(self) -> None:
        self._closed = False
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

    def publish(self) -> None:
        self.generation += 1
        for queue in tuple(self.subscribers):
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
