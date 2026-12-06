"""A membership probe without an answer stays unknown; it is not "not a member" (#776).

Failure cases, written before the fix:
- U1 a OneBot timeout on the pinned account's probe is read as "not a member" and
  route reconciliation moves the group's route to another account;
- U2 the explicit pin health check reports a timed-out probe as an unhealthy pin;
- U3 a disconnected Bot (``ApiNotAvailable``) is read as "not a member";
- D1 once errors propagate, the platform's own refusal (``ActionFailed``: the account
  left the group) stops the scan instead of letting it pick the member account;
- unknown writes anything to the route.

Real PresenceRouter, SQLite routes and the built-in OneBot social operations; only the
Bot's ``call_api`` is scripted. Artifact: ``test-results/route-membership-unknown.json``.
"""

import json
from pathlib import Path

import pytest
from nonebot.adapters.onebot.v11.exception import ActionFailed, ApiNotAvailable, NetworkError
from tests.support.canonical_identity import ensure_presence
from tests.support.social_identity_cases import Bot, social_env

from yuki.conversation.canonical_db_models import SpaceActiveRouteModel

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "route-membership-unknown.json"
RESULTS: dict[str, object] = {}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


class ScriptedBot(Bot):
    def __init__(self, account, failure=None):
        super().__init__(account)
        self.failure = failure

    async def call_api(self, action, **params):
        if action == "get_group_member_info" and self.failure is not None:
            self.calls.append((action, params))
            raise self.failure
        return await super().call_api(action, **params)


async def _route(env):
    async with env.db.read_session() as session:
        route = await session.get(SpaceActiveRouteModel, env.space)
        return {"presence_id": route.presence_id, "generation": route.route_generation}


async def _two_accounts(database, tmp_path, failure):
    env = await social_env(database, tmp_path)
    pinned = ScriptedBot(env.bot.self_id, failure)
    env.registry.disconnect(env.bot)
    env.registry.connect(pinned, provider_id="snowluma", presence_id=env.presence)
    other = ScriptedBot("80002")
    async with database.immediate_session() as session:
        second = await ensure_presence(session, other.self_id)
    env.registry.connect(other, provider_id="snowluma", presence_id=second)
    return env, second


@pytest.mark.parametrize(
    "case,failure",
    [
        ("U1_U2_timeout", NetworkError("WebSocket call api timeout")),
        ("U3_disconnected", ApiNotAvailable()),
    ],
)
async def test_probe_without_an_answer_keeps_the_route(database, tmp_path, case, failure):
    env, _ = await _two_accounts(database, tmp_path, failure)
    before = await _route(env)
    outcomes = {}
    for name, call in (
        ("space_send_pin_healthy", lambda: env.router.space_send_pin_healthy(env.space)),
        ("reconcile_space", lambda: env.router.reconcile_space(env.space)),
    ):
        try:
            outcomes[name] = await call()
        except Exception as exc:  # the observed outcome is the fact under test
            outcomes[name] = type(exc).__name__
    facts = {"before": before, "after": await _route(env), "outcomes": outcomes}
    RESULTS[case] = facts
    assert facts["after"] == before, facts
    assert outcomes == {
        "space_send_pin_healthy": type(failure).__name__,
        "reconcile_space": type(failure).__name__,
    }, facts


async def test_platform_refusal_is_not_a_member_and_the_member_account_takes_over(
    database, tmp_path
):
    env, second = await _two_accounts(
        database, tmp_path, ActionFailed(status="failed", retcode=100, msg="not in group")
    )
    before = await _route(env)
    outcome = await env.router.reconcile_space(env.space)
    facts = {"before": before, "outcome": outcome, "after": await _route(env)}
    RESULTS["D1_left_group"] = facts
    assert outcome == "taken", facts
    assert facts["after"] == {"presence_id": second, "generation": before["generation"] + 1}
