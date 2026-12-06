"""The SnowLuma reverse WebSocket checks the access token before it reserves an account.

Failure cases, written before the fix (#785):
- a socket without the token, naming an online account, is refused as a provider
  conflict (the account's online state decides) instead of for the missing token;
- a socket with the wrong token gets anything other than the token refusal;
- while an unauthenticated socket is still closing, the real SnowLuma reconnect for the
  same account is refused as a provider conflict;
- an authenticated second connection for an online account is no longer refused.
"""

import asyncio

import nonebot
import pytest
from nonebot.config import Config, Env
from nonebot.drivers import Request, WebSocket
from nonebot.drivers.fastapi import Driver
from nonebot.exception import WebSocketClosed

from yuki.adapters.onebot.provider_adapter import (
    PROVIDER_CONFLICT_CATEGORY,
    SnowLumaOneBotAdapter,
)
from yuki.gateway.providers import builtin_provider_catalog
from yuki.gateway.registry import GatewayConnectionRegistry, configure_process_registry

TOKEN = "reverse-ws-test-token"


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr(Driver, "_adapters", {})
    monkeypatch.setattr(Driver, "_bot_connection_hook", set())
    monkeypatch.setattr(Driver, "_bot_disconnection_hook", set())
    driver = Driver(Env(_env_file=None), Config(_env_file=None, onebot_access_token=TOKEN))
    monkeypatch.setattr(nonebot, "_driver", driver)
    driver.register_adapter(SnowLumaOneBotAdapter)
    configure_process_registry(GatewayConnectionRegistry(providers=builtin_provider_catalog()))
    try:
        yield driver._adapters[SnowLumaOneBotAdapter.get_name()]
    finally:
        configure_process_registry(None)


class Socket(WebSocket):
    """A reverse WebSocket for account 8000 whose peer decides when to hang up or close."""

    def __init__(self, token=None, *, stall_close=False):
        headers = {"X-Self-ID": "8000"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        super().__init__(request=Request("GET", "ws://bot/onebot", headers=headers))
        self.accepted = asyncio.Event()
        self.hang_up = asyncio.Event()
        self.closing = asyncio.Event()
        self.closed_with = None
        self.release = asyncio.Event()
        if not stall_close:
            self.release.set()

    @property
    def closed(self):
        return self.closed_with is not None

    async def accept(self):
        self.accepted.set()

    async def close(self, code=1000, reason=""):
        self.closed_with = self.closed_with or (code, reason)
        self.closing.set()
        await self.release.wait()

    async def receive(self):
        await self.hang_up.wait()
        raise WebSocketClosed(1000)

    receive_text = receive_bytes = receive

    async def send_text(self, data):
        raise AssertionError("not exercised")

    send_bytes = send_text


async def test_unauthenticated_socket_is_refused_for_the_token_not_the_online_account(adapter):
    online = Socket(TOKEN)
    serving = asyncio.create_task(adapter._handle_ws(online))
    try:
        await asyncio.wait_for(online.accepted.wait(), 5)
        assert "8000" in adapter.driver.bots
        for token, reason in (
            (None, "Missing Authorization Header"),
            ("wrong", "Authorization Header is invalid"),
            (TOKEN, PROVIDER_CONFLICT_CATEGORY),
        ):
            probe = Socket(token)
            await asyncio.wait_for(adapter._handle_ws(probe), 5)
            assert not probe.accepted.is_set()
            assert probe.closed_with == (1008, reason)
    finally:
        online.hang_up.set()
        await serving


async def test_closing_unauthenticated_socket_does_not_hold_the_account(adapter):
    probe = Socket(stall_close=True)
    probing = asyncio.create_task(adapter._handle_ws(probe))
    try:
        await asyncio.wait_for(probe.closing.wait(), 5)
        snowluma = Socket(TOKEN)
        snowluma.hang_up.set()
        await asyncio.wait_for(adapter._handle_ws(snowluma), 5)
        assert snowluma.accepted.is_set()
        assert probe.closed_with == (1008, "Missing Authorization Header")
    finally:
        probe.release.set()
        await probing
