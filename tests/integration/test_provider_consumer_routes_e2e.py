"""#976. Private management → existing consumers → two loopback vendors.

Failures to distinguish before running:
* Adding a profile or changing its routes replaces the main key, fallback order or
  an unselected purpose. The fallback is unusable despite showing up in inventory.
* New catalog values look correct but an already open plugin session, the next
  Self Reflection batch or Dream's distillation still uses the previous connection.
* On restoration a consumer stays on the new vendor. Switching back rewrites a
  credential, probes a vendor or loses the existing profile on restart.
* Rotating the new profile for memory alone also moves plugin traffic or retains
  the stale key for a later return to the same profile.
* A model or authorization header reaches the wrong vendor, a consumer never
  dispatches, or the replay artifact contains credentials or chat bodies.
"""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from itertools import groupby

from tests.integration.test_command_secrets_e2e import FIRST, SECOND
from tests.integration.test_management_provider_e2e import apply, profile
from tests.integration.test_model_impact_e2e import _save
from tests.support.manage_scene import ManageScene, tool_calls
from tests.support.one_api_vendor import OneApiVendor, refusal

from yuki.model_runtime.models import ModelTask
from yuki.plugin_host.session_facade import BoundAgentSessionFacade
from yuki_plugin_sdk.api import PLUGIN_API_VERSION
from yuki_plugin_sdk.sessions import CreateAgentSessionRequest, RunAgentSessionRequest

BACKUP = "synthetic-backup-976"
ROTATED = "synthetic-aux-rotation-976"


def _sessions(scene):
    return BoundAgentSessionFacade(
        service=scene.app.plugins.sessions,
        plugin_id="fixture.session",
        actor_user_id=scene.owner,
        current_group_id=None,
        approved_permissions=("agent.session",),
    )


@contextmanager
def _observe(scene, other, trace, task, expected, aux_key=None):
    """Compare actual wire destinations and keys. Save no headers, prompts or ports."""
    vendors = {"original": scene.vendor, "new": other}
    starts = {name: len(vendor.requests) for name, vendor in vendors.items()}
    yield
    targets = {
        "main-model": ("original", FIRST),
        "backup-model": ("original", BACKUP),
        "aux-model": ("new", aux_key),
    }
    models = []
    for endpoint, vendor in vendors.items():
        for request in vendor.requests[starts[endpoint] :]:
            model = request["body"]["model"]
            destination, key = targets[model]
            assert endpoint == destination
            assert request["authorization"] == f"Bearer {key}"
            models.append(model)
            trace.append({"task": task, "vendor": endpoint, "model": model, "key_matches": True})
    assert [name for name, _ in groupby(models)] == expected, models


def _memory_response(body):
    function = body["tools"][0]["function"]
    fields = function["parameters"]["properties"]
    if "episodes" in fields:
        event = json.loads(body["messages"][-1]["content"])["events"][-1]
        episode = {
            "title": "核对配置",
            "passages": [{"evidence_refs": [event["ref"]], "content": "我核对了这次设置。"}],
            "importance": 3,
        }
        output = {"episodes": [episode]}
    else:
        # Dream has no facts to distill, edits to make or highlights to select.
        output = {name: [] for name, value in fields.items() if value.get("type") == "array"}
    return tool_calls((function["name"], output), prefix="memory")


async def _consume(scene, other, session_id, day, routes, aux_key):
    trace = []

    def observe(task):
        return _observe(scene, other, trace, task, [f"{routes[task]}-model"], aux_key)

    with observe(ModelTask.CHAT_AGENT):
        await scene.say("核对一下这次设置")
        assert scene.transcript[-1]["handled"] == "chat"
    with observe(ModelTask.PLUGIN_AGENT_SESSION):
        result = await _sessions(scene).run(
            RunAgentSessionRequest(session_id=session_id, user_input="继续上一次的讨论")
        )
        assert result.text

    normal = scene.answers["/chat/completions"]
    scene.answers["/chat/completions"] = _memory_response
    with observe(ModelTask.MEMORY_SELF_REFLECTION):
        worker = scene.app.memory_self_reflection_worker
        assert await worker.process_once(day, force=True)
    with observe(ModelTask.MEMORY_DREAM):
        dream = scene.app.memory_dream_worker
        plan = await dream._service.plan_incremental(scheduled_slot=day.date().isoformat())
        assert plan.statistics.distill_clusters
        await dream._drain_active()
        final = await dream.status(plan.public_id)
        assert final.status.value == "completed" and final.completed_clusters
        assert not final.failed_clusters
    scene.answers["/chat/completions"] = normal
    return trace


async def test_private_provider_routes_reach_consumers(database, tmp_path, loopback_provider):
    settings = {
        "memory_self_reflection_event_threshold": 1,
        "memory_self_reflection_quiet_seconds": 0,
    }
    async with ManageScene(
        database, tmp_path, names=("main", "backup"), overrides=settings
    ) as scene:
        await scene.say(f"/ai secret model main {FIRST}")
        await scene.say(f"/ai secret model backup {BACKUP}")
        await scene.admin("model fallback backup")
        (before,) = await scene.say("现在各用途用的什么？", ["model inventory"])
        original = before["routes"]
        picked = {
            task: "aux"
            for task, purpose in before["purposes"].items()
            if not purpose["optional"] and task != ModelTask.CHAT_AGENT
        }
        memory = {ModelTask.MEMORY_DREAM: "aux", ModelTask.MEMORY_SELF_REFLECTION: "aux"}
        await scene.app.plugins.installations.upsert_discovered(
            plugin_id="fixture.session",
            name="Fixture",
            version="1.0.0",
            plugin_api=PLUGIN_API_VERSION,
            yuki_requires=">=4.0.0",
            manifest_hash="ab" * 32,
            entrypoint="fixture:Plugin",
            requested_permissions=("agent.session",),
        )
        session = await _sessions(scene).create(
            CreateAgentSessionRequest(name="核对", instructions="核对我发来的内容。")
        )
        await scene.app.memory_self_reflection_worker._repository.scan_new_events()
        day = datetime(2026, 12, 1, 12, tzinfo=UTC)
        with OneApiVendor(scene.answers) as other:
            new = profile(
                other.base_url,
                model="aux-model",
                protocol="chat_completions",
                structured_output_mode="function_tool",
                capabilities=["tools"],
            )
            actions = [
                (
                    f"{other.base_url}\n{SECOND}\naux-model，除主聊天外所有文本用途都切过去",
                    {"aux": new},
                    picked,
                    SECOND,
                ),
                (
                    "恢复原来的文本路由",
                    {},
                    {k: original[k] for k in picked},
                    SECOND,
                ),
                (
                    f"给 aux 更新密钥，只把自省和 Dream 切过去\n{ROTATED}",
                    {"aux": {"key": {"line": 2}}},
                    memory,
                    ROTATED,
                ),
                ("把其他非主文本用途也切回 aux", {}, picked, ROTATED),
            ]
            records = []
            previous = before["purposes"]
            for text, profiles, routes, key in actions:
                command = apply(profiles=profiles, routes=routes)
                sent = len(other.requests)
                (result,) = await scene.say(text, [command])
                assert result["success"], result
                changed = result["change"]
                assert changed["keys_updated"] == len(profiles)
                assert not changed["tested"] and len(other.requests) == sent
                (after,) = await scene.say("查一下设置", ["model inventory"])
                assert after["routes"] == {**original, **routes}
                assert after["fallbacks"] == before["fallbacks"] and after["matches_loaded"]
                assert after["purposes"]["chat_agent"]["running"] == ["main", "backup"]
                for task, current in after["purposes"].items():
                    receipt = changed["purposes"][task]
                    assert receipt["before"] == previous[task]["running"]
                    assert receipt["saved"] == receipt["running"] == current["running"]
                previous = after["purposes"]
                observed = await _consume(
                    scene, other, session.session_id, day, after["routes"], key
                )
                records.append(
                    {
                        "purposes": changed["purposes"],
                        "keys_updated": changed["keys_updated"],
                        "observed": observed,
                    }
                )
                day += timedelta(days=1)

            await scene.close()
            await scene.start()
            cold = await _consume(
                scene, other, session.session_id, day, {**original, **picked}, ROTATED
            )
            scene.models["main-model"] = lambda _: refusal(401, "not accepted")
            with _observe(scene, other, cold, ModelTask.CHAT_AGENT, ["main-model", "backup-model"]):
                await scene.say("测试主聊备用")
                assert scene.transcript[-1]["handled"] == "chat"
            artifact = {"switches": records, "restart": cold}
            assert all(value not in str(artifact) for value in (ROTATED, BACKUP))
            _save("consumers", artifact)
