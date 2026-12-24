"""Personal HTTP ingress exercises Memory without a QQ account projection."""

import json
from uuid import uuid4

from sqlalchemy import select
from tests.conftest import make_settings
from tests.support.model_executor import InjectedModelExecutor
from tests.support.service_dependencies import tool_dependencies
from tests.unit.test_app_messages import admin as admin
from tests.unit.test_app_messages import app_env as app_env
from tests.unit.test_app_messages import drain
from tests.unit.test_client_api import bearer, pair, person_and_code
from tests.unit.test_memory_mutation import _service

from yuki.identity.db_models import IdentityBindingModel
from yuki.llm.fake import FakeLLMProvider
from yuki.memory.models import MemoryFactQuery
from yuki.memory.self_reflection.repository import SelfReflectionRepository
from yuki.memory.self_reflection.service import SelfReflectionService
from yuki.persistence.people_repository import PeopleRepository
from yuki.services.agent_tools import AgentToolService


async def test_app_memory_write_search_detail_and_correction_keep_original_person(
    app_env, database, monkeypatch
):
    env = app_env
    person, code = await person_and_code(env.client)
    device = await pair(env.client, code)
    chat = env.harness.processor._chat
    runtimes = []
    original = chat._run_agent

    async def capture(key, messages, runtime, **kwargs):
        runtimes.append(runtime)
        return await original(key, messages, runtime, **kwargs)

    monkeypatch.setattr(chat, "_run_agent", capture)
    env.provider._responder = lambda _: "setup"
    response = await env.client.post(
        "/client/v1/messages",
        headers=bearer(device["token"]),
        json={"request_id": str(uuid4()), "text": "我喜欢喝茶，现在改为喜欢咖啡"},
    )
    assert response.status_code == 200, response.text
    await drain(env)
    runtime = runtimes[0]
    assert runtime.require_actor().person_id == person
    profile = await PeopleRepository(database).get(person_id=person)
    assert profile is not None and profile.user_id == person
    async with database.read_session() as reader:
        assert not await reader.scalar(
            select(IdentityBindingModel.id).where(
                IdentityBindingModel.person_id == person, IdentityBindingModel.platform == "qq"
            )
        )
    mutations, facts, ledger, _ = _service(database)
    tools = AgentToolService(
        settings=make_settings(database.url),
        ledger=ledger,
        memories=facts,
        memory_mutations=mutations,
        **tool_dependencies(database, make_settings(database.url)),
    )
    created = (
        await tools.execute(
            "save_memory",
            json.dumps(
                {
                    "target": {"person_id": person},
                    "content": "喜欢喝茶",
                    "kind": "preference",
                    "quote": "我喜欢喝茶",
                }
            ),
            runtime,
        )
    ).model_payload()
    assert created["outcome"] == "committed", created
    fact_id = created["fact_id"]
    fact = await facts.get_fact(fact_id)
    assert fact.canonical_subject_person_id == person
    assert [row.id for row in await facts.list_person(person_id=person)] == [fact_id]
    found = (await tools.execute("search_memory", '{"query":"喝茶"}', runtime)).model_payload()
    assert [row["fact_id"] for row in found["memories"]] == [fact_id]
    assert found["memories"][0]["person_id"] == person
    assert "space_id" not in found["memories"][0]
    detail = (
        await tools.execute("search_memory", json.dumps({"fact_id": fact_id}), runtime)
    ).model_payload()
    # The App private chat is the person's own: the quoted inbound is shown as evidence.
    assert detail == {
        "memories": [
            {
                **found["memories"][0],
                "evidence": [
                    {"event_id": runtime.effective_trigger_event_id, "excerpt": "我喜欢喝茶"}
                ],
            }
        ]
    }
    corrected = (
        await tools.execute(
            "edit_memory",
            json.dumps(
                {
                    "fact_id": fact_id,
                    "action": "correct",
                    "content": "喜欢咖啡",
                    "quote": "喜欢咖啡",
                }
            ),
            runtime,
        )
    ).model_payload()
    assert corrected["applied"] == "correct", corrected
    assert corrected["replaced_fact_id"] == fact_id
    replacement = await facts.get_fact(corrected["fact_id"])
    assert (
        replacement.canonical_subject_person_id == person and replacement.supersedes_id == fact_id
    )


async def test_app_only_self_reflection_claim_and_write_do_not_require_qq_binding(
    app_env, database
):
    env = app_env
    person, code = await person_and_code(env.client)
    device = await pair(env.client, code)
    repository = SelfReflectionRepository(database)
    await repository.scan_new_events()
    env.provider._responder = lambda _: "收到"
    response = await env.client.post(
        "/client/v1/messages",
        headers=bearer(device["token"]),
        json={"request_id": str(uuid4()), "text": "你很喜欢认真核对事实"},
    )
    assert response.status_code == 200, response.text
    await drain(env)
    await repository.scan_new_events()
    (batch,) = await repository.claim_due(
        scheduled_slot="app-reflection",
        event_threshold=1,
        character_threshold=1,
        max_wait_seconds=0,
        max_events=10,
        max_characters=16000,
        force=True,
        self_name="Yuki",
    )
    assert batch.state.canonical_person_id == person
    assert batch.state.external_person_id is None
    mutations, facts, _, _ = _service(database, self_memory_enabled=True)
    provider = FakeLLMProvider(
        lambda _: json.dumps(
            {
                "proposals": [
                    {
                        "operation": "create",
                        "category": "self_preference",
                        "kind": "preference",
                        "memory_key": "self:verify",
                        "content": "我喜欢认真核对事实",
                        "importance": 3,
                        "confidence": 0.8,
                        "reason": "current feedback",
                        "evidence_refs": ["event_1"],
                        "visibility": "current_scope",
                    }
                ]
            }
        )
    )
    service = SelfReflectionService(
        settings=make_settings(database.url, self_memory_enabled=True),
        repository=repository,
        mutations=mutations,
        models=InjectedModelExecutor(provider),
    )
    payload, *_ = await service._input(batch)
    assert payload.person_id == person and payload.private_peer_user_id is None
    assert await service.reflect(batch) == (1, 1)
    async with database.read_session() as reader:
        assert not await reader.scalar(
            select(IdentityBindingModel.id).where(
                IdentityBindingModel.person_id == person, IdentityBindingModel.platform == "qq"
            )
        )
    visible = await facts.repository.list_facts(
        MemoryFactQuery(
            scope_type="self",
            visibility_type="private",
            canonical_visibility_person_id=person,
        )
    )
    assert len(visible) == 1 and visible[0].canonical_visibility_person_id == person
