"""A real plan request and its next renewal, on the loopback sign-in service.

Failure cases before implementation:

* Login, listing models, reading status, or a standalone client starts a timer. A
  model POST instead waits for the next request to refresh. Concurrent requests
  multiply timers, a retired pool stops renewal, or a timer retains a turn context.
* An early timer consumes a grant before the existing renewal window, a clock jump
  renews an expired grant, or a short grant or an idle account keeps renewing.
* A timer revives a logged-out account, refreshes its replacement, or rotates the
  grant already replaced by another process. A foreground request races a timer.
* Closing before a deadline starts a refresh. Closing during a rotation loses the
  newly issued token. A cancelled request prevents the rotation reaching disk.
* Temporary failure destroys the original login or retries in the background,
  a terminal refusal is retried, or a malformed grant escapes the background
  task or logs private material. A renewal
  issues a model request or changes which grant a subsequent request sends.

* A refreshed grant explicitly losing plan access is used for a model POST, or
  an omitted scope discards the last explicit grant.

The existing plan E2E covers cancellation, 401 recovery, fallback and usage.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.conftest import make_settings
from tests.integration.test_chatgpt_plan_e2e import (
    SECRET,
    _callback,
    _executor,
    _openai,
    _outcome,
    _plan,
)

from yuki.application.lifecycle import LifecycleRegistry
from yuki.application.modules.model_runtime import ModelRuntimeModule
from yuki.llm.base import LLMAuthenticationError
from yuki.model_runtime import oauth_accounts
from yuki.model_runtime.models import ModelRoute, ModelTask, OAuthAccount
from yuki.model_runtime.oauth_accounts import REFRESH_MARGIN_SECONDS, OAuthAccounts
from yuki.model_runtime.pool import ModelClientPool
from yuki.model_runtime.profiles import ModelProfileCatalog

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "plan-refresh-ahead-e2e.json"
RESULTS = {}


@pytest.fixture(scope="module", autouse=True)
def _artifact():
    yield
    output = json.dumps(RESULTS, sort_keys=True, indent=2)
    assert SECRET not in output
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(output + "\n")


@pytest.fixture
async def advance(monkeypatch):
    """Move the test's loop and account clock between completed HTTP calls."""
    loop = asyncio.get_running_loop()
    original = loop.time
    elapsed = wall = 0.0
    monkeypatch.setattr(loop, "time", lambda: original() + elapsed)
    monkeypatch.setattr(
        oauth_accounts,
        "time",
        SimpleNamespace(time=lambda: time.time() + wall, monotonic=time.monotonic),
    )

    async def move(seconds, *, wall_seconds=None):
        nonlocal elapsed, wall
        elapsed += seconds
        wall += seconds if wall_seconds is None else wall_seconds
        # Enqueue a barrier behind all the due timers.
        barrier = asyncio.Event()
        loop.call_at(loop.time(), barrier.set)
        await barrier.wait()

    return move


@asynccontextmanager
async def _runtime(database, monkeypatch, tmp_path):
    async with _openai(monkeypatch) as server:
        profile = _plan(server)
        catalog = ModelProfileCatalog(
            profiles={profile.id: profile},
            routes={task: ModelRoute(task=task, profile_id=profile.id) for task in ModelTask},
            oauth_accounts={"main": OAuthAccount()},
        )
        lifecycle = LifecycleRegistry()
        settings = make_settings(database.url, model_profiles_file=tmp_path / "model.toml")
        runtime = ModelRuntimeModule(
            settings.model_runtime,
            catalog,
            database,
            lifecycle=lifecycle,
        ).build()
        await lifecycle.start()
        try:
            accounts = runtime.accounts
            await accounts.complete("main", _callback(server, await accounts.begin("main")))
            server.token_seen.clear()
            yield server, runtime, lifecycle
        finally:
            await lifecycle.close()


def _counts(server):
    return {
        "renewals": sum(x["grant_type"] == "refresh_token" for x in server.token_calls),
        "model_posts": len(server.bodies),
    }


async def _due(server, advance):
    await advance(server.expires_in - REFRESH_MARGIN_SECONDS)
    await asyncio.wait_for(server.token_seen.wait(), timeout=3)


async def test_one_renewal_on_use_beyond_pool_reload(database, monkeypatch, tmp_path, advance):
    async with _runtime(database, monkeypatch, tmp_path) as (server, app, _):
        turn = ContextVar("turn", default=None)
        inherited = []
        issue = app.accounts._token_request

        async def observe(client, **form):
            inherited.append(turn.get())
            return await issue(client, **form)

        monkeypatch.setattr(app.accounts, "_token_request", observe)
        token = turn.set("completed")
        try:
            answers = await asyncio.gather(_outcome(app.executor), _outcome(app.executor))
            assert all(error is None for error, _ in answers)
        finally:
            turn.reset(token)
        app.executor.apply_catalog(app.profiles, ModelClientPool(accounts=app.accounts))
        # The loop timer fires early relative to wall time. Do not renew yet.
        await advance(server.expires_in - REFRESH_MARGIN_SECONDS, wall_seconds=0)
        assert await app.accounts.access_token("main") == f"{SECRET}access-1"
        await _due(server, advance)
        assert await app.accounts.access_token("main") == f"{SECRET}access-2"
        assert inherited == [None]
        # Moving into the next grant's renewal window without using it does nothing.
        await advance(server.expires_in - REFRESH_MARGIN_SECONDS)
        # A local sign-in URL reads under the same lock without making a token request.
        await app.accounts.begin("main")
    assert _counts(server) == {"renewals": 1, "model_posts": 2}
    RESULTS["one_shot"] = _counts(server)


async def test_foreground_joins_rotation(database, monkeypatch, tmp_path, advance):
    async with _runtime(database, monkeypatch, tmp_path) as (server, app, _):
        assert (await _outcome(app.executor))[0] is None
        server.token_delay = 0.05
        await _due(server, advance)
        assert (await _outcome(app.executor))[0] is None
    assert _counts(server) == {"renewals": 1, "model_posts": 2}
    assert server.bearers[-1] == f"Bearer {SECRET}access-2"
    RESULTS["overlap"] = _counts(server)


async def test_shutdown_drains_rotation(database, monkeypatch, tmp_path, advance):
    async with _runtime(database, monkeypatch, tmp_path) as (server, app, lifecycle):
        assert (await _outcome(app.executor))[0] is None
        server.token_delay = 0.05
        (before,) = await app.accounts.views()
        await _due(server, advance)
        await lifecycle.close()
        (after,) = await app.accounts.views()
        assert after.expires_at > before.expires_at
        # A new process reads the rotated grant immediately, with no token call.
        other = OAuthAccounts(app.accounts._path)
        assert await other.access_token("main") == f"{SECRET}access-2"
    assert _counts(server) == {"renewals": 1, "model_posts": 1}
    RESULTS["shutdown"] = _counts(server)


@pytest.mark.parametrize(
    "case", ["discovery", "standalone", "logout", "replacement", "expired", "closed", "short"]
)
async def test_no_renewal(database, monkeypatch, tmp_path, advance, case):
    async with _runtime(database, monkeypatch, tmp_path) as (server, app, lifecycle):
        other = OAuthAccounts(app.accounts._path)
        window = server.expires_in - REFRESH_MARGIN_SECONDS
        if case == "discovery":
            await app.accounts.views()
            await app.accounts.access_token("main")
            await app.clients.get(app.profiles.profiles["plan"]).list_models()
        elif case == "standalone":
            standalone = _executor(database, other, _plan(server))
            try:
                assert (await _outcome(standalone))[0] is None
            finally:
                await standalone.close()
        else:
            if case == "short":
                server.expires_in = REFRESH_MARGIN_SECONDS
                await advance(window)
            assert (await _outcome(app.executor))[0] is None
            if case == "logout":
                assert await other.sign_out("main")
            if case == "replacement":
                server.expires_in -= 1
                await other.complete("main", _callback(server, await other.begin("main")))
            if case == "closed":
                await lifecycle.close()
        await advance(server.expires_in + 1 if case == "expired" else window)
        await app.accounts.begin("main")
    assert _counts(server)["renewals"] == (1 if case == "short" else 0)
    RESULTS[case] = _counts(server)


@pytest.mark.parametrize(
    ("case", "failure"),
    [
        ("outage", (503, {"error": "server_error"})),
        ("terminal", (400, {"error": "invalid_grant"})),
        ("malformed", (200, {"access_token": f"{SECRET}partial"})),
    ],
)
async def test_no_background_retry(database, monkeypatch, tmp_path, advance, caplog, case, failure):
    async with _runtime(database, monkeypatch, tmp_path) as (server, app, lifecycle):
        assert (await _outcome(app.executor))[0] is None
        server.token_failures = [failure]
        await _due(server, advance)
        await lifecycle.close()
        assert _counts(server) == {"renewals": 1, "model_posts": 1}
        other = OAuthAccounts(app.accounts._path)
        if case == "terminal":
            with pytest.raises(LLMAuthenticationError):
                await other.access_token("main")
        else:
            # The next explicit use may try the original grant again.
            assert await other.access_token("main") == f"{SECRET}access-2"
        assert _counts(server)["renewals"] == (1 if case == "terminal" else 2)
    assert SECRET not in caplog.text
    assert "plan_renewal_failed" in caplog.text
    RESULTS[case] = _counts(server)


@pytest.mark.parametrize("scope", [None, "openid", ""])
async def test_refresh_scope_controls_current_dispatch(
    database, monkeypatch, tmp_path, advance, scope
):
    async with _runtime(database, monkeypatch, tmp_path) as (server, app, _):
        server.scope = scope
        window = server.expires_in - REFRESH_MARGIN_SECONDS
        # No model use yet, so the first POST must refresh in the foreground.
        await advance(window)
        error, _ = await _outcome(app.executor)
        (view,) = await app.accounts.views()
        if scope is None:
            # The issuer omitted the field. Previously granted scopes survive.
            assert error is None and view.status == "active"
            assert _counts(server) == {"renewals": 1, "model_posts": 1}
        else:
            assert isinstance(error, LLMAuthenticationError)
            assert view.status == "plan_disabled" and not view.plan_scope
            await advance(window)
            await app.accounts.begin("main")
            assert _counts(server) == {"renewals": 1, "model_posts": 0}
    RESULTS[f"scope_{scope}"] = _counts(server)
