"""A stored Work source is parsed once; unknown or malformed authority fails loudly.

Failure cases (each a stored ``runtime_work.source_json`` the resumer is handed):

- an origin no entry point writes, with no owner (``system_task``, ``proactive_private``);
- an owner no entry point writes;
- neither owner nor origin;
- a known variant with a field of the wrong JSON type (string generation or event);
- SELF carrying a Person, an account, a person_id or a trigger event;
- SELF without its run, instruction, Conversation or generation;
- a plugin invocation without its plugin, approved revision or permission;
- a JSON value that is not an object (SQLite already refuses text that is not JSON).

Before the typed boundary the first three were skipped silently and the rest failed
later, in recovery, with an unrelated error or none. Every stored shape an entry point
writes today, and the retired shapes earlier releases left behind, still parse and
encode back to the bytes they were stored with.
"""

import json
import time
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import insert
from tests.support.runtime_execution import make_work_resumer
from tests.support.social_identity_cases import social_env

from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work

SELF = {
    "origin": "self_initiative",
    "principal_kind": "self",
    "initiative_run_id": "run-1",
    "conversation_id": "c",
    "generation": 1,
    "space_id": "space-1",
    "presence_id": "presence-1",
    "group_id": "20001",
    "bot_user_id": "80001",
    "actor_user_id": "",
    "instruction": "继续原工作",
    "delivery_contract": "return_to_caller",
}
PLUGIN = {
    "owner": "plugin_invocation",
    "plugin_id": "example",
    "approval_revision": "rev-1",
    "permission": "agent.invoke",
    "generation": 1,
}

FAILURES = {
    "unknown_origin": {"origin": "system_task", "generation": 1},
    "proactive_origin": {"origin": "proactive_private", "generation": 1},
    "unknown_owner": {"owner": "plugin_session", "origin": "user_message", "generation": 1},
    "no_owner_or_origin": {"generation": 1, "actor_person_id": "person-1"},
    "string_generation": {"origin": "user_message", "generation": "1", "trigger_event_id": 5},
    "string_event": {"origin": "user_message", "generation": 1, "trigger_event_id": "5"},
    "numeric_person": {"origin": "user_message", "generation": 1, "actor_person_id": 7},
    "self_with_person": {**SELF, "actor_person_id": "person-1"},
    "self_with_account": {**SELF, "actor_user_id": "10001"},
    "self_with_person_id": {**SELF, "person_id": "person-1"},
    "self_with_event": {**SELF, "trigger_event_id": 3},
    "self_without_run": {k: v for k, v in SELF.items() if k != "initiative_run_id"},
    "self_without_instruction": {k: v for k, v in SELF.items() if k != "instruction"},
    "plugin_without_permission": {k: v for k, v in PLUGIN.items() if k != "permission"},
    "plugin_without_revision": {k: v for k, v in PLUGIN.items() if k != "approval_revision"},
    "not_an_object": [],
    "null": None,
}

# What each entry point writes today, and retired shapes earlier releases stored.
STORED = {
    "message": {
        "actor_user_id": "10001",
        "actor_person_id": "person-1",
        "principal_kind": "person",
        "origin": "user_message",
        "trigger_event_id": 41,
        "bot_user_id": "80001",
        "generation": 1,
        "conversation_id": "c",
        "actor_is_superuser": False,
        "presence_id": "presence-1",
        "read_scope": '{"delegation_id": null, "memory": [], "plugin_id": null}',
    },
    "message_without_anchor": {"origin": "user_message", "generation": 1},
    "self_group": SELF,
    "self_private": {
        **{k: v for k, v in SELF.items() if k != "group_id"},
        "user_id": "10001",
        "space_id": None,
    },
    "self_bound": {**SELF, "actor_person_id": "", "read_scope": "{}"},
    "automation": {
        "owner": "automation",
        "origin": "scheduled_automation",
        "automation_id": 3,
        "automation_run_id": 9,
        "script_hash": "hash",
        "parent_execution_id": "automation:9:hash",
        "conversation_id": "c",
        "generation": 1,
        "principal_kind": "person",
        "actor_person_id": "person-1",
        "actor_user_id": "10001",
        "presence_id": "presence-1",
        "space_id": None,
        "bot_user_id": "80001",
        "current_group_id": None,
        "instruction": "提醒喝茶",
        # Retired keys of an earlier automation writer.
        "source_step_id": "s1",
        "max_model_requests": None,
    },
    "plugin_background": {
        "owner": "plugin_background",
        "plugin_id": "example",
        "trigger_event_id": 41,
        "conversation_id": "c",
        "generation": 1,
        "presence_id": "presence-1",
        "space_id": "space-1",
        "bot_user_id": "80001",
        "origin": "plugin_background",
        "actor_user_id": "",
        "execution_boundary": "boundary",
        "parent_execution_id": "plugin:1",
        "delivery_contract": "return_to_caller",
    },
    "plugin_invocation": {
        **PLUGIN,
        "actor_person_id": None,
        "principal_kind": "self",
        "actor_source": {
            "user_id": "",
            "bot_user_id": "80001",
            "group_id": "20001",
            "origin": "self_initiative",
            "instruction": "summarize",
            "event_id": None,
            "execution_id": "initiative:run-1",
            "person_id": None,
            "conversation_id": "c",
            "presence_id": "presence-1",
            "mentioned_user_ids": [],
            "mentioned_person_ids": [],
            "principal_kind": "self",
            "initiative_run_id": "run-1",
            "automation_run_id": None,
            "platform": "qq",
            "space_id": "space-1",
            "proactive_turn_id": None,
            # Retired with the platform message identity.
            "platform_message_id": None,
        },
        "execution_source": {**SELF, "work_id": "parent"},
        "trigger_event_id": None,
        "instruction": "summarize",
        "context_data": "",
        "context_profile": "none",
        "conversation_key": "qq:group:20001",
        "model_limit": None,
        "tool_limit": 0,
        "person_id": None,
        "space_id": "space-1",
        "presence_id": "presence-1",
        "bot_user_id": "80001",
        "actor_is_superuser": False,
        "origin": "self_initiative",
        "actor_user_id": "",
        "execution_boundary": "boundary",
        "parent_execution_id": "initiative:run-1",
        "delivery_contract": "return_to_caller",
        "allowed_tools": ["send"],
    },
    "worker": {**SELF, "work_id": "child", "parent_work_id": "parent", "worker": True},
    "delegation_record": {**SELF, "work_id": "record", "parent_work_id": None},
    "retired_plugin_session": {"origin": "plugin_session", "generation": 1, "trigger_id": 5},
    "retired_automation": {"origin": "scheduled_automation", "generation": 1, "step_id": "s"},
    # What the seven-day worker archive writes when it releases the worker's source.
    "archived_worker": {},
}


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


async def stored_work(database, conversation_id, source_json):
    identity = str(uuid4())
    async with database.immediate_session() as session:
        await session.execute(
            insert(work).values(
                id=identity,
                conversation_id=conversation_id,
                generation=1,
                source_key=f"boundary:{identity}",
                source_json=source_json,
                goal="stored source",
                state="queued",
                created=time.time(),
                updated=time.time(),
            )
        )
    return await WorkRepository(database).get(identity)


@pytest.mark.parametrize("case", sorted(FAILURES))
async def test_stored_source_that_is_not_a_known_authority_fails_at_the_boundary(
    database, tmp_path, case
):
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    row = await stored_work(database, env.context.conversation_id, encoded(FAILURES[case]))
    generate = AsyncMock(side_effect=AssertionError("must not run"))
    resumer = make_work_resumer(
        repository,
        ledger=None,
        scopes=None,
        turns=None,
        router=None,
        config=None,
        generate_self=generate,
        generate_wakeup=generate,
    )

    with pytest.raises(ValueError):
        await resumer.resume(row)

    # Nothing ran and nothing settled the Work from a source nobody could read.
    after = await repository.get(row["id"])
    assert after["state"] == "queued" and after["revision"] == row["revision"]
    generate.assert_not_awaited()


@pytest.mark.parametrize("case", sorted(STORED))
async def test_every_stored_shape_parses_and_encodes_to_its_stored_bytes(database, tmp_path, case):
    from yuki.runtime.work_source import parse_work_source

    env = await social_env(database, tmp_path)
    row = await stored_work(database, env.context.conversation_id, encoded(STORED[case]))

    source = parse_work_source(row["source_json"])

    assert source.encode() == row["source_json"]
    assert source.as_json() == STORED[case]
