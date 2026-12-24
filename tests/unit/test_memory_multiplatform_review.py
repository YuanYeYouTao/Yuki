"""Original canonical Memory subjects and paid decisions survive transport changes."""

import pytest
from sqlalchemy import select, update
from tests.unit.test_dream_owner_projection import _scene

from yuki.llm.fake import FakeLLMProvider
from yuki.memory.dream.db_models import MemoryDreamClusterPreviewModel
from yuki.memory.dream.service import DreamBudgetExhausted
from yuki.model_runtime.request_accounting import before_provider_request
from yuki.persistence.models import (
    MemoryEvidenceModel,
)


async def transfer_qq(database):
    from tests.support.memory_identity import transfer_account

    await transfer_account(database, "1001")


class AccountingProvider(FakeLLMProvider):
    async def complete(self, request):
        account = before_provider_request.get()
        if account is not None:
            await account()
        return await super().complete(request)


@pytest.mark.parametrize("budget_spent", [False, True])
async def test_paid_dream_preview_survives_account_transfer_without_another_call(
    database, budget_spent
):
    provider = AccountingProvider(
        lambda _: '{"actions":[{"operation":"keep","source_refs":["memory_1","memory_2"]}]}'
    )
    service, _, dreams, run, cluster, rows = await _scene(database, provider, owner="person_group")
    preview = await service.preview_cluster(run.public_id, cluster.id)
    before_fingerprint = (await service._input(rows))[2]
    if budget_spent:
        assert await dreams.reserve_model_call(
            run_public_id=run.public_id, cluster_id=cluster.id, maximum=1
        )
    await transfer_qq(database)
    current = await dreams.cluster_facts(cluster)
    assert current[0].subject_user_id is None
    assert (await service._input(current))[2] == before_fingerprint
    assert await service.process_cluster(await dreams.get_run(run.public_id), cluster) == (
        0,
        1,
        True,
    )
    assert len(provider.requests) == 1
    async with database.read_session() as reader:
        saved = await reader.scalar(
            select(MemoryDreamClusterPreviewModel).where(
                MemoryDreamClusterPreviewModel.public_id == preview.preview_public_id
            )
        )
        assert saved.source_fingerprint == before_fingerprint and saved.status == "applied"
    assert (await dreams.get_run(run.public_id)).model_calls == int(budget_spent)


async def test_changed_dream_source_cannot_reuse_paid_preview_at_request_limit(database):
    provider = AccountingProvider(
        lambda _: '{"actions":[{"operation":"keep","source_refs":["memory_1","memory_2"]}]}'
    )
    service, facts, dreams, run, cluster, rows = await _scene(
        database, provider, owner="person_group"
    )
    preview = await service.preview_cluster(run.public_id, cluster.id)
    preview_id = preview.preview_public_id
    assert await dreams.reserve_model_call(
        run_public_id=run.public_id, cluster_id=cluster.id, maximum=1
    )
    evidence = (await facts.list_evidence(rows[0].id))[0]
    async with database.immediate_session() as writer:
        await writer.execute(
            update(MemoryEvidenceModel)
            .where(MemoryEvidenceModel.id == evidence.id)
            .values(excerpt="原证据已经修改")
        )
    with pytest.raises(DreamBudgetExhausted):
        await service.process_cluster(await dreams.get_run(run.public_id), cluster)
    assert len(provider.requests) == 1
    assert (await dreams.get_run(run.public_id)).model_calls == 1
    async with database.read_session() as reader:
        saved = await reader.scalar(
            select(MemoryDreamClusterPreviewModel).where(
                MemoryDreamClusterPreviewModel.public_id == preview_id
            )
        )
        assert saved.status == "stale"
