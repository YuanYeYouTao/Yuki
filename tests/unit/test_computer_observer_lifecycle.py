"""Unsupported protocol is not a retry loop; authority signals may coalesce, shutdown is final."""

import asyncio
from contextlib import asynccontextmanager

import pytest
from tests.support.client_identity import client_identity_service

from yuki.client_api.computer import ClientComputer


class UnavailableSandbox:
    def __init__(self, error):
        self.error = error
        self.calls = 0

    @asynccontextmanager
    async def stream(self, _method, _arguments):
        self.calls += 1
        raise self.error
        yield  # pragma: no cover


@pytest.mark.parametrize("error", [ValueError("unknown_method"), NotImplementedError()])
async def test_unsupported_observer_stops_and_only_explicit_start_tries_again(database, error):
    sandbox = UnavailableSandbox(error)
    computer = ClientComputer(client_identity_service(database), sandbox)
    try:
        await computer.start()
        await asyncio.wait_for(computer._tasks[0], 1)
        assert sandbox.calls == 1
        await computer.start()
        await asyncio.wait_for(computer._tasks[0], 1)
        assert sandbox.calls == 2
    finally:
        await computer.close()


class ObservedSandbox:
    def __init__(self):
        self.active = set()
        self.owners = set()
        self.peak = 0
        self.started = asyncio.Queue()

    @asynccontextmanager
    async def stream(self, _method, _arguments):
        task = asyncio.current_task()
        self.active.add(task)
        self.owners.add(task)
        self.peak = max(self.peak, len(self.active))
        self.started.put_nowait(task)
        try:
            yield {"control": {"holder": "none"}}, asyncio.StreamReader(), None
        finally:
            self.active.discard(task)


async def test_concurrent_restart_and_close_leave_one_observer_then_no_orphan_subscription(
    database,
):
    sandbox = ObservedSandbox()
    hints = database.commit_hints
    previous = set(hints.subscribers)
    computer = ClientComputer(client_identity_service(database), sandbox)
    try:
        await computer.start()
        await sandbox.started.get()
        await computer.close()
        await asyncio.gather(computer.start(), computer.start())
        await sandbox.started.get()
        assert sandbox.peak == 1 and len(sandbox.active) == 1
        await asyncio.gather(computer.start(), computer.close(), computer.start(), computer.close())
    finally:
        await computer.close()
    assert not sandbox.active
    assert all(task.done() for task in sandbox.owners)
    assert hints.subscribers == previous


async def test_restart_surfaces_unexpected_completed_observer_error(database):
    sandbox = UnavailableSandbox(RuntimeError("actual unexpected observer failure"))
    computer = ClientComputer(client_identity_service(database), sandbox)
    try:
        await computer.start()
        with pytest.raises(RuntimeError, match="actual unexpected observer failure"):
            await computer._tasks[0]
        with pytest.raises(RuntimeError, match="actual unexpected observer failure"):
            await computer.start()
    finally:
        await computer.close()
