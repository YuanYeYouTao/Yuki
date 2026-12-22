"""Real SQLite worker isolation, recovery and shared-budget contracts."""

from tests.support.social_identity_cases import social_env
from tests.support.work_sources import message_source

from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.work_repository import WorkRepository


async def read_results(repository, lease, work_id):
    """The parent's next paired response has shown its model every returned result."""
    while rows := await repository.pending(lease, work_id=work_id):
        await repository.stage(lease, [row["id"] for row in rows], "read-results")
        await repository.consume(lease, "read-results")


async def stack(database, tmp_path):
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    lease = await repository.acquire(env.context.conversation_id, 1)
    parent = await repository.accept(
        lease, source_key="parent", source=message_source(), goal="draw"
    )
    workers = SubagentRepository(repository)
    identity = await workers.start(
        lease, parent["id"], "spawn", {"goal": "draw"}, admission_enabled=True
    )
    return repository, workers, lease, parent, identity
