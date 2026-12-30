"""#976. A private model apply travels through QQ and a loopback Main.

Failure cases:
- The owner loses the role after selecting a key and routes, but either change lands.
- A concurrent key-only save keeps the same profile text. The old request overwrites
  the new key, publishes some of its routes, or claims to have loaded those routes.
- Replaying a successful call after a second rotation checks today's revision,
  recomputes the original running routes, reuses the old key or repeats the effect.
- A receipt or generated report contains a synthetic key or its private slot.
"""

import pytest
from tests.integration.test_command_secrets_e2e import FIRST, SECOND
from tests.integration.test_management_provider_e2e import apply
from tests.integration.test_model_impact_e2e import _save
from tests.support.manage_scene import ManageScene

from yuki.capabilities.invocation import current_invocation
from yuki.model_runtime.secrets import read_model_secrets


@pytest.fixture
async def scene(database, tmp_path, loopback_provider):
    async with ManageScene(database, tmp_path, names=("main", "aux")) as running:
        yield running


def _change(revision, destination):
    return apply(
        revision=revision,
        profiles={"aux": {"key": {"line": 2}}},
        routes={"memory_dream": destination, "memory_self_reflection": destination},
    )


@pytest.mark.parametrize("interruption", ["revoke", "rotate"])
async def test_private_apply_rechecks_authority_and_bundle(scene, monkeypatch, interruption):
    await scene.say(f"/ai secret model aux {FIRST}")
    (before,) = await scene.say("查一下用途", ["model inventory"])
    original = scene.profiles.read_bytes()
    operations = scene.app.command_service.management.commands.operations.model
    prepare = operations.executor.prepare_chat_command
    competing = FIRST + "-concurrent"

    async def interrupt(*args, **kwargs):
        # Interleave precisely after selecting the private source and before
        # submitting the prepared change. The other editor retains the alias.
        command = await prepare(*args, **kwargs)
        if interruption == "revoke":
            await scene.set_owner(False)
        else:
            bundle = await operations.files.read()
            document = bundle["document"]
            alias = document["profiles"]["aux"]["api_key_env"]
            await operations.files.save(
                bundle["revision"], {"document": document, "api_keys": {alias: competing}}
            )
        return command

    with monkeypatch.context() as patch:
        patch.setattr(operations.executor, "prepare_chat_command", interrupt)
        (refused,) = await scene.say(
            f"两项记忆都切换到 aux 并更新密钥\n{SECOND}", [_change(before["revision"], "aux")]
        )
    if interruption == "revoke":
        assert refused["error"] == "capability_denied"
        await scene.set_owner(True)
    else:
        assert refused["error"] == "version_conflict"
    (after,) = await scene.say("现在实际用了哪些？", ["model inventory"])
    assert after["matches_loaded"] and after["purposes"] == before["purposes"]
    assert (after["revision"] != before["revision"]) == (interruption == "rotate")
    assert scene.profiles.read_bytes() == original
    assert list(read_model_secrets(scene.profiles)[1].values()) == [
        competing if interruption == "rotate" else FIRST
    ]
    _save(
        f"apply-{interruption}",
        {"result": refused, "before": before["purposes"], "after": after["purposes"]},
    )


async def test_private_apply_replays_the_original_loaded_routes(scene, monkeypatch):
    (before,) = await scene.say("查一下用途", ["model inventory"])
    management = scene.app.command_service.management
    execute = management.execute
    calls = []

    async def record(name, arguments, runtime):
        calls.append((name, arguments, runtime, current_invocation.get()))
        return await execute(name, arguments, runtime)

    with monkeypatch.context() as patch:
        patch.setattr(management, "execute", record)
        (original,) = await scene.say(
            f"两项记忆用 aux 并更新密钥\n{FIRST}", [_change(before["revision"], "aux")]
        )
    assert original["success"]
    (updated,) = await scene.say(
        f"两项记忆切回 main，aux 换密钥\n{SECOND}", [_change(original["revision"], "main")]
    )
    assert updated["success"]
    for task in ("memory_dream", "memory_self_reflection"):
        assert original["change"]["purposes"][task]["running"] == ["aux"]
        assert updated["change"]["purposes"][task]["running"] == ["main"]
    audits = {row.id for row in await scene.audits()}
    ((name, arguments, runtime, context),) = calls
    token = current_invocation.set(context)
    try:
        replay = await execute(name, arguments, runtime)
    finally:
        current_invocation.reset(token)
    assert replay.ok and {key: replay.data[key] for key in original} == original
    assert {row.id for row in await scene.audits()} == audits
    (current,) = await scene.say("确认生效范围", ["model inventory"])
    assert current["revision"] == updated["revision"] and current["matches_loaded"]
    assert current["purposes"] == before["purposes"]
    assert list(read_model_secrets(scene.profiles)[1].values()) == [SECOND]
    assert not scene.probes
    _save("apply-replay", [original, updated, replay.data, current["purposes"]])
