"""The fixed prefix of a Main request, measured, for compaction fixtures.

Several E2E place a seeded public history just below the soft compaction trigger and
let a turn cross it. The history and the turn's rounds are written by the test; the
fixed prefix (system prompt, program rules and tool schemas) is whatever the code says
today and grows whenever a prompt or tool description does. These fixtures set their
trigger a fixed distance above the measured prefix, so the history's place relative to
the trigger does not depend on today's prompt length (#894 cross review).

The probe sends one short user message through the same harness on its own copy of the
template database and estimates the first Main request with the estimator the trigger
compares against (``estimate_request_tokens``, schemas included).
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import chained, oracle
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env

from yuki.domain.messages import ChatResponse
from yuki.identity.write_settings import IdentityWriteSettings, configure_identity_write_settings
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.capacity import estimate_request_tokens
from yuki.persistence.database import Database

PROBE_TEXT = "Please record this."
# Measured 2026-12-17 at prefix 17666 (scan step 100 below, 500 above): the three users
# pass with the trigger this far above the prefix in (12390, 21300] for
# test_public_compact_mid_round_e2e, (12331, 18300] for test_public_checkpoint_scope_e2e
# and (12234, 21300] for test_event_render_purity_e2e. 13500 keeps the seeded history
# a little below the trigger, about 1100 tokens clear of the lower edge.
TRIGGER_ABOVE_PREFIX = 13_500
_measured: list[int] = []


async def _measure(template: Path, directory: Path) -> int:
    path = directory / "probe.db"
    await asyncio.to_thread(directory.mkdir)
    await asyncio.to_thread(shutil.copyfile, template, path)
    database = Database(f"sqlite+aiosqlite:///{path.as_posix()}")
    configure_identity_write_settings(IdentityWriteSettings())
    provider = FakeLLMProvider(lambda request: ChatResponse("NO_REPLY", 0))
    try:
        env = await social_env(database, directory)
        harness = build_harness(
            database, make_settings(database.url, enabled_groups_csv="20001"), provider
        )
        bind_main_contract(harness, directory)
        chat = harness.processor._chat
        chat._tools.social_service = env.service
        env.service.runtime_config = chat._runtime_config
        await harness.processor.handle(chained(env, PROBE_TEXT, "fixed-prefix"), MemorySender())
    finally:
        await database.close()
    (first, *_) = [request for request in provider.requests if oracle(request) == "main"]
    return estimate_request_tokens(first)


@pytest.fixture
async def compact_trigger(_database_template: Path, tmp_path: Path) -> int:
    """The soft trigger: the measured prefix of a one-line Main request plus a fixed
    distance. The prefix is measured once per test process."""
    if not _measured:
        _measured.append(await _measure(_database_template, tmp_path / "fixed-prefix"))
    return _measured[0] + TRIGGER_ABOVE_PREFIX
