"""Exercise idle model connections through the real Responses adapter and HTTP/1.1.

Failure cases specified before changing the pool:
* A live TCP connection is discarded across the HTTPX default idle interval or
  a timeout override, even though the provider client itself looks reusable.
* A second credential source for the same endpoint uses the first socket.
* An idle socket closed by the server is used again or the next request is lost.
* A POST on a reused socket gets a truncated response, then is silently replayed
  or treated as a success. Closing the owning pool leaves a live socket behind.
"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from tests.integration.test_model_fallback_chain_e2e import _Upstream
from tests.integration.test_model_transport_failure_e2e import KEY_ENV, REPLIES, REQUEST, _profile

from yuki.llm.base import LLMUnavailableError
from yuki.model_runtime.pool import ModelClientPool


class _Connections(_Upstream):
    def __init__(self):
        super().__init__(REPLIES["responses"])
        self.accepted: list[asyncio.StreamWriter] = []

    async def handle(self, reader, writer):
        self.accepted.append(writer)
        await super().handle(reader, writer)


async def test_idle_reuse_peer_close_and_interrupted_response(monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1")
    upstream = _Connections()
    other_key = "MODEL_IDLE_E2E_OTHER_KEY"
    pool = ModelClientPool(secret_overrides={KEY_ENV: "first", other_key: "second"})
    accepted = {}
    async with upstream as url:
        profile = _profile("responses", url)
        other = _profile("responses", url, id="other", api_key_env=other_key)
        try:
            first = pool.get(profile)
            second = pool.get(other)
            assert (await first.complete(REQUEST)).content == "ok"
            accepted["initial"] = len(upstream.accepted)
            assert (await second.complete(REQUEST)).content == "ok"
            accepted["other_credential"] = len(upstream.accepted)

            # Both sockets have delivered complete responses. Only one peer sends FIN.
            closing = upstream.accepted[-1]
            closing.close()
            await closing.wait_closed()
            await asyncio.sleep(httpx.Limits().keepalive_expiry)

            shared = pool.get(profile, timeout_seconds=profile.timeout_seconds * 2)
            assert (await shared.complete(REQUEST)).content == "ok"
            accepted["after_idle"] = len(upstream.accepted)
            assert (await second.complete(REQUEST)).content == "ok"
            accepted["after_peer_close"] = len(upstream.accepted)

            upstream.script = ["cut"]
            before = upstream.requests
            with pytest.raises(LLMUnavailableError) as error:
                await first.complete(REQUEST)
            accepted["cut_reply"] = len(upstream.accepted)
            assert isinstance(error.value.__cause__, httpx.RemoteProtocolError)
        finally:
            await pool.close()
        # Observe EOF at the server before the fixture cancels open handlers.
        async with asyncio.timeout(profile.timeout_seconds):
            await asyncio.gather(*upstream.handlers)

    evidence = {
        "accepted_tcp_total": accepted,
        "httpx_default_idle_seconds": httpx.Limits().keepalive_expiry,
        "remaining_connections": len(upstream.handlers),
        "cut_error": type(error.value).__name__,
        "cut_posts": upstream.requests - before,
        "posts": upstream.requests,
    }
    artifact = Path("test-results/model-idle-reuse-e2e.json")
    artifact.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(artifact.write_text, json.dumps(evidence, indent=2) + "\n", "utf-8")
    assert accepted == {
        "initial": 1,
        "other_credential": 2,
        "after_idle": 2,
        "after_peer_close": 3,
        "cut_reply": 3,
    }
    assert evidence["cut_posts"] == 1
    assert evidence["posts"] == 5
