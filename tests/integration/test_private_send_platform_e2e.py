"""E2E: a private message to a person leaves on the platform the task came from.

Production 2026-12-26: somebody gave Yuki a task on QQ. Two of the private messages the task
sent them went to their Telegram, which they had not used for two months: a send that names
only the person takes that person's default route, whatever platform the task came from.

Failure cases, written before the implementation:

R1  A task from one platform reaches the person on another, although they have an account on
    the first; the same for a third person the task writes to.
R2  Somebody without an account on that platform can no longer be reached at all.
R3  A person whose route is paused is written to after all.
R4  An entry the caller chose, or an answer in the person's own chat, moves elsewhere.
R5  A task from the personal App stops at the App instead of the person's chat platform.
R6  Yuki has two accounts on the task's platform, the person's route names one, and the send
    leaves through the task's (``test_social_illustration_recovery.py``, ``…independent_of_
    its_actual_private_target``; found by CI after the first version).

The artifact ``test-results/private-send-platform/result.json`` is byte-identical for
identical input.
"""

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, update
from tests.support.person_merge import merge_persons
from tests.support.social_identity_cases import social_env

from yuki.conversation.canonical_db_models import PersonActiveRouteModel
from yuki.gateway.providers.telegram import TelegramClient
from yuki.identity.canonical_repository import create_person_binding, create_presence
from yuki.identity.db_models import IdentityBindingModel
from yuki.identity.routing import RouteSendError
from yuki.social.service import SocialError

OUTPUT = Path(__file__).resolve().parents[2] / "test-results" / "private-send-platform"
FACTS = {}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / "result.json").write_text(
        json.dumps(FACTS, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


@pytest.fixture
async def both(database, tmp_path):
    """The person has QQ and Telegram; Telegram is their default route, as in production."""
    env = await social_env(database, tmp_path)
    now = datetime.now(UTC)
    telegram = TelegramClient("offline-fixture-token")
    telegram.self_id = "80002"
    telegram.call = AsyncMock(return_value={"message_id": 17})
    async with database.immediate_session() as session:
        env.telegram_binding = await create_person_binding(
            session, external_account_id="10002", display_name="T", now=now, platform="telegram"
        )
        env.telegram_only = env.telegram_binding.person_id
        presence = await create_presence(
            session, external_account_id=telegram.self_id, now=now, platform="telegram"
        )
    env.registry.connect(telegram, provider_id="telegram", presence_id=presence.id)
    assert await env.router.cas_takeover_person(env.telegram_only) == "taken"
    env.telegram, env.telegram_presence = telegram, presence.id
    yield env
    await telegram.close()


async def _merge(env):
    async with env.db.immediate_session() as session:
        await merge_persons(session, env.telegram_only, env.person)
        # Telegram was the last private chat they used, long ago.
        await session.execute(
            delete(PersonActiveRouteModel).where(PersonActiveRouteModel.person_id == env.person)
        )
        session.add(
            PersonActiveRouteModel(
                person_id=env.person,
                identity_binding_id=env.telegram_binding.id,
                presence_id=env.telegram_presence,
                paused=False,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )


async def _send(env, target, **context):
    env.bot.calls.clear()
    env.telegram.call.reset_mock()
    call = replace(env.context, call_id=str(uuid4()), **context)
    try:
        result = await env.service.execute("send", {"text": "report", "target": target}, call)
        assert result["status"] == "succeeded", result
    except (SocialError, RouteSendError) as error:
        return str(error)
    return {
        "qq": [p["user_id"] for action, p in env.bot.calls if action == "send_private_msg"],
        "telegram": [c.args[1]["chat_id"] for c in env.telegram.call.await_args_list],
    }


async def test_the_platform_of_the_task_comes_first(both):
    env = both
    await _merge(env)
    person = {"person_id": env.person}
    FACTS["sent"] = {
        "from_qq": await _send(env, person, presence_id=env.presence),
        "from_telegram": await _send(env, person, presence_id=env.telegram_presence),
        "no_platform_known": await _send(env, person),
        "chosen_entry": await _send(
            env, {"binding_id": env.telegram_binding.id}, presence_id=env.presence
        ),
    }
    async with env.db.immediate_session() as session:
        await session.execute(
            update(IdentityBindingModel)
            .where(
                IdentityBindingModel.person_id == env.person,
                IdentityBindingModel.id != env.telegram_binding.id,
            )
            .values(status="ended", ended_at=datetime.now(UTC))
        )
    FACTS["sent"]["no_qq_account"] = await _send(env, person, presence_id=env.presence)
    telegram, qq = {"qq": [], "telegram": ["10002"]}, {"qq": [10001], "telegram": []}
    assert FACTS["sent"] == {
        "from_qq": qq,
        "from_telegram": telegram,
        "no_platform_known": telegram,
        "chosen_entry": telegram,
        "no_qq_account": telegram,
    }


async def test_a_paused_route_and_the_app_keep_their_rules(both):
    env = both
    await _merge(env)
    async with env.db.immediate_session() as session:
        app = await create_presence(
            session, external_account_id="yuki-app", now=datetime.now(UTC), platform="app"
        )
        account = await create_person_binding(
            session,
            external_account_id="yuki-app-person",
            display_name="A",
            now=datetime.now(UTC),
            platform="app",
        )
        await merge_persons(session, account.person_id, env.person)
    person = {"person_id": env.person}
    from_app = await _send(env, person, presence_id=app.id)
    async with env.db.immediate_session() as session:
        await session.execute(
            update(PersonActiveRouteModel)
            .where(PersonActiveRouteModel.person_id == env.person)
            .values(paused=True)
        )
    FACTS["rules"] = {
        "from_app": from_app,
        "paused": await _send(env, person, presence_id=env.presence),
    }
    assert FACTS["rules"] == {
        "from_app": {"qq": [], "telegram": ["10002"]},
        "paused": "route_paused",
    }
