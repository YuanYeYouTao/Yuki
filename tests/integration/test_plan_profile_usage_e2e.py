"""A mutable model profile is not the owner of earlier ChatGPT plan charges.

Failure cases, before implementation:
- Replacing the model and rate card reprices an earlier, already completed call.
- Reassigning or deleting a profile moves or erases the original account's usage.
- Reusing an API profile name on a plan bills the plan for the earlier API call,
  even if the vendor and model ID also match.
- A new chain can bypass the original weekly limit after the profile disappears.

Only loopback sign-in and model servers are used. Each input row is a real executor write.
Run: uv run --extra dev pytest -q tests/integration/test_plan_profile_usage_e2e.py
Artifact: test-results/plan-profile-usage-e2e.json
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from tests.integration.test_chatgpt_plan_e2e import (
    CALL_CREDITS,
    CHAT_ONLY_RESPONSES,
    _answer,
    _backup,
    _executor,
    _message,
    _openai,
    _outcome,
    _plan,
    _signed_in,
    _usage,
)
from tests.integration.test_model_fallback_chain_e2e import _Upstream

from yuki.llm.base import LLMQuotaExhaustedError
from yuki.model_runtime.models import CreditRates, OAuthAccount
from yuki.model_runtime.plan_usage import plan_usage
from yuki.model_runtime.profiles import ModelProfileCatalog
from yuki.model_runtime.repository import ModelInvocationRepository

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "plan-profile-usage-e2e.json"
RESULTS: dict[str, Any] = {}
ANSWER = _answer(_message("paid"), usage=_usage(1000, 900, 50))


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "suite": "tests/integration/test_plan_profile_usage_e2e.py",
        "suite_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "scenarios": RESULTS,
    }
    ARTIFACT.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


@pytest.fixture
async def plan(monkeypatch, tmp_path):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    async with _openai(monkeypatch, ANSWER) as server:
        yield server, await _signed_in(server, tmp_path)


async def _paid(database, accounts, profile) -> ModelProfileCatalog:
    executor = _executor(database, accounts, profile)
    try:
        error, reply = await _outcome(executor)
        assert error is None and reply.total_tokens
        return executor.router.catalog
    finally:
        await executor.close()


async def test_old_calls_keep_the_rate_at_dispatch(database, plan):
    server, accounts = plan
    original = _plan(server)
    await _paid(database, accounts, original)
    cheaper = _plan(
        server,
        model="new-model",
        credit_rates=CreditRates(input=20, cached_input=1, output=100),
    )
    current = await _paid(database, accounts, cheaper)
    assert [r["model"] for r in server.bodies] == [original.model, cheaper.model]
    usage = await plan_usage(current, ModelInvocationRepository(database), "main")
    assert usage.credits == pytest.approx(CALL_CREDITS + CALL_CREDITS / 10)
    RESULTS["changed_model"] = {"requests": len(server.bodies), "credits": usage.credits}


async def test_reused_name_does_not_move_charges_to_another_account(database, plan):
    server, accounts = plan
    profile = _plan(server)
    original = await _paid(database, accounts, profile)
    moved = ModelProfileCatalog(
        profiles={profile.id: _plan(server, oauth_account="new")},
        routes=original.routes,
        oauth_accounts={"main": OAuthAccount(), "new": OAuthAccount()},
    )
    records = ModelInvocationRepository(database)
    old = await plan_usage(moved, records, "main")
    new = await plan_usage(moved, records, "new")
    assert (old.credits, new.credits) == pytest.approx((CALL_CREDITS, 0))
    RESULTS["changed_account"] = {"main": old.credits, "new": new.credits}


async def test_deleted_profile_keeps_usage_and_limit_on_the_account(database, plan):
    server, accounts = plan
    await _paid(database, accounts, _plan(server))
    # The old profile no longer exists. Another on that account now heads the route.
    executor = _executor(
        database,
        accounts,
        _plan(server, "other"),
        policy=OAuthAccount(weekly_credit_limit=CALL_CREDITS),
    )
    try:
        usage = await plan_usage(
            executor.router.catalog, ModelInvocationRepository(database), "main"
        )
        assert usage.reached and usage.credits == pytest.approx(CALL_CREDITS)
        error, reply = await _outcome(executor)
        assert isinstance(error, LLMQuotaExhaustedError) and reply is None
        assert len(server.bodies) == 1
        RESULTS["removed"] = {"credits": usage.credits, "blocked_new_chain": usage.reached}
    finally:
        await executor.close()


async def test_same_name_api_call_does_not_count_against_a_plan(database, plan):
    server, accounts = plan
    subscription = _plan(server)
    async with _Upstream(CHAT_ONLY_RESPONSES) as url:
        api = _backup(url).model_copy(update={"id": subscription.id, "model": subscription.model})
        await _paid(database, accounts, api)
    catalog = await _paid(database, accounts, subscription)
    usage = await plan_usage(catalog, ModelInvocationRepository(database), "main")
    assert usage.credits == pytest.approx(CALL_CREDITS)
    RESULTS["previous_api"] = {"plan_credits": usage.credits, "plan_calls": len(server.bodies)}
