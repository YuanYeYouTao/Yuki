"""Replay with pytest tests/integration/test_memory_model_routes_e2e.py.

Failure inventory before changes:
- A template or wizard route cannot dispatch parsed self-reflection and Dream results.
- A head or backup lacking the selected structured capability is accepted. A text-only
  route with neither capability is refused or a backup silently changes the request mode.
- A one-shot memory request is rejected by a chat-only history compatibility rule when
  moving from a Responses head to a Chat Completions backup across protocols.
- A missing key blocks application startup, unrelated edits or an unauthenticated local
  model. Search dispatches without a declared key or changes to an unselected backend.
- Memory's emit_result tool is mistaken for a chat search consumer. An unused Chat
  Completions bridge then blocks startup even though search belongs only to Main or SDK.
- A head with no credentials charges a physical request or never reaches its backup.
"""

import json
import tomllib
from pathlib import Path

import pytest
import tomlkit
from tests.support.manage_scene import ManageScene, tool_calls, write_profiles
from tests.support.one_api_vendor import OneApiVendor, chat_answer

from yuki.llm.base import LLMConfigurationError
from yuki.memory.dream.models import DreamOutput
from yuki.memory.self_reflection.models import SelfReflectionOutput
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.model_runtime.executor import TaskModelExecutor
from yuki.model_runtime.models import ModelTask
from yuki.model_runtime.pool import ModelClientPool
from yuki.model_runtime.profiles import ModelRuntimeConfigurationError, parse_model_profile_catalog
from yuki.model_runtime.routes import ModelRouter
from yuki.model_runtime.structured import StructuredTaskRunner
from yuki.web.base import WebSearchError
from yuki.web.models import WebSearchRequest
from yuki.web.route_context import current_web_model_task

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results/memory-model-routes-e2e.json"
REFLECT = ModelTask.MEMORY_SELF_REFLECTION
DREAM = ModelTask.MEMORY_DREAM
RESULTS = {}


@pytest.fixture(autouse=True, scope="module")
def _save():
    yield
    ARTIFACT.parent.mkdir(exist_ok=True, parents=True)
    ARTIFACT.write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


async def _run(models, task):
    output = SelfReflectionOutput if task == REFLECT else DreamOutput
    result = await StructuredTaskRunner(models).run(
        task=task,
        instruction="Return an empty result.",
        structured_input={"task": task},
        output_model=output,
    )
    assert result == output()


def _reply(body):
    if body.get("tools"):
        return tool_calls(("emit_result", {}), prefix="memory")
    return chat_answer("{}")


def _mode(body):
    if body.get("tools"):
        assert body["tools"][0]["function"]["name"] == "emit_result"
        return "function_tool"
    if "response_format" in body:
        assert body["response_format"]["type"] == "json_schema"
        return "json_schema"
    if "generationConfig" in body:
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        return "json_schema"
    return "text_json"


@pytest.mark.parametrize(
    "template", ["model_profiles.example.toml", "model_profiles.providers.example.toml"]
)
async def test_examples_reach_both_memory_consumers(template):
    gemini = {
        "candidates": [
            {"content": {"role": "model", "parts": [{"text": "{}"}]}, "finishReason": "STOP"}
        ]
    }
    with OneApiVendor(
        {"/chat/completions": _reply, ":generateContent": lambda _body: (200, gemini)}
    ) as vendor:
        environment = {"LLM_REASONING_EFFORT": "medium"}
        for name in ("LLM", "GEMINI", "ANTHROPIC", "LLM_FLASH"):
            environment[name + "_BASE_URL"] = vendor.base_url
            environment[name + "_MODEL"] = name.lower()
            environment[name + "_API_KEY"] = "test-secret"
        catalog = parse_model_profile_catalog(
            (ROOT / "config" / template).read_text(), environment=environment
        )
        models = TaskModelExecutor(
            router=ModelRouter(catalog), pool=ModelClientPool(secret_overrides=environment)
        )
        try:
            for task in (REFLECT, DREAM):
                await _run(models, task)
        finally:
            await models.close()
        observed = [_mode(request["body"]) for request in vendor.requests]
        assert observed == [
            catalog.profiles[catalog.routes[task].profile_id].structured_output_mode.value
            for task in (REFLECT, DREAM)
        ]
        RESULTS[template] = observed


@pytest.mark.parametrize(
    "mode,required",
    [("function_tool", ["tools"]), ("json_schema", ["structured_output"]), ("text_json", [])],
)
async def test_main_and_fallback_share_one_structured_request(
    tmp_path, mode, required, monkeypatch
):
    monkeypatch.delenv("UNCONFIGURED_MEMORY_KEY", raising=False)
    with OneApiVendor({"/chat/completions": _reply}) as vendor:
        path = write_profiles(tmp_path / "models.toml", vendor.base_url, "main", "memory", "spare")
        config = tomllib.loads(path.read_text())
        for task in (REFLECT, DREAM):
            config["routes"][task.value] = "memory"
        head = config["profiles"]["memory"]
        spare = config["profiles"]["spare"]
        head.update(structured_output_mode=mode, capabilities=required)
        spare.update(
            structured_output_mode="function_tool" if mode == "text_json" else "text_json",
            capabilities=required,
        )
        config["fallbacks"] = {task.value: ["spare"] for task in (REFLECT, DREAM)}
        if required:
            for profile in (head, spare):
                profile["capabilities"] = []
                with pytest.raises(ModelRuntimeConfigurationError, match=required[0]):
                    parse_model_profile_catalog(tomlkit.dumps(config))
                profile["capabilities"] = required
        for key in ("", "UNCONFIGURED_MEMORY_KEY"):
            head["api_key_env"] = key
            if key:
                head["protocol"] = "responses"
            catalog = parse_model_profile_catalog(tomlkit.dumps(config))
            models = TaskModelExecutor(router=ModelRouter(catalog), pool=ModelClientPool())
            try:
                for task in (REFLECT, DREAM):
                    await _run(models, task)
            finally:
                await models.close()
        requests = [(r["body"]["model"], _mode(r["body"])) for r in vendor.requests]
        assert requests == [("memory-model", mode)] * 2 + [("spare-model", mode)] * 2
        RESULTS[mode] = requests


async def test_missing_key_cold_start_and_search_no_dispatch(database, tmp_path, monkeypatch):
    monkeypatch.delenv("UNCONFIGURED_MEMORY_KEY", raising=False)
    async with ManageScene(database, tmp_path, names=("main", "memory", "spare")) as scene:
        await scene.close()
        doc = tomllib.loads(scene.profiles.read_text())
        head = doc["profiles"]["memory"]
        head.update(api_key_env="UNCONFIGURED_MEMORY_KEY")
        doc["profiles"]["lookup"] = {**head, "protocol": "responses", "model": "search-model"}
        head["search_mode"] = "bridge"
        doc["profiles"]["main"]["search_connection"] = "lookup"
        doc["search"] = {"mode": "native"}
        doc["routes"][REFLECT.value] = "memory"
        doc["routes"][DREAM.value] = "memory"
        doc["fallbacks"] = {REFLECT.value: ["spare"]}
        scene.profiles.write_text(tomlkit.dumps(doc))
        await scene.start()
        await scene.admin("model edit spare timeout_seconds 12")
        assert (
            tomllib.loads(scene.profiles.read_text())["profiles"]["spare"]["timeout_seconds"] == 12
        )
        await scene.close()
        await scene.start()
        scene.models["spare-model"] = _reply
        before = len(scene.vendor.requests)
        token = current_web_model_task.set(ModelTask.CHAT_AGENT)
        try:
            with pytest.raises(WebSearchError, match="未发出请求") as error:
                await scene.app.web_provider.search(WebSearchRequest("no HTTP"))
            assert error.value.code == "search_unavailable"
        finally:
            current_web_model_task.reset(token)
        with pytest.raises(LLMConfigurationError):
            await _run(scene.app.models, DREAM)
        assert len(scene.vendor.requests) == before
        await _run(scene.app.models, REFLECT)
        requests = scene.vendor.requests[before:]
        assert [(r["body"]["model"], r["authorization"]) for r in requests] == [("spare-model", "")]
        await scene.app.model_invocations.writer.close()
        recorded = [
            (row.profile_id, row.physical_request_count, row.success)
            for row in await scene.rows(ModelInvocationModel)
            if row.task in {REFLECT, DREAM}
        ]
        assert recorded == [("memory", 0, False), ("spare", 1, True)]
        RESULTS["missing_key"] = recorded


async def test_legacy_memory_routes_remain_repairable_without_silent_changes(database, tmp_path):
    """An older deployment can have both memory tasks on a tool-less function_tool
    profile of any name. It must still start, report and preserve the original routes,
    and refuse both requests before HTTP. An unrelated edit may proceed, but assigning
    another incompatible profile must fail. A normal text_json edit must restore both.
    """
    tasks = (REFLECT, DREAM)
    name, other = "notebook", "archive"
    async with ManageScene(database, tmp_path, names=("main", name, other)) as scene:
        await scene.close()
        old = tomllib.loads(scene.profiles.read_text())
        for profile in (name, other):
            old["profiles"][profile].update(structured_output_mode="function_tool", capabilities=[])
        old["routes"].update({task.value: name for task in tasks})
        original = tomlkit.dumps(old).encode()
        scene.profiles.write_bytes(original)
        await scene.start()
        (inventory,) = await scene.say("检查现有的记忆设置", ["model inventory"])
        missing = inventory["missing_capabilities"]
        assert missing == {task.value: ["tools"] for task in tasks}
        saved = inventory["saved"][f"model.{name}"]
        assert saved["structured_output_mode"] == "function_tool" and saved["capabilities"] == []
        for task in tasks:
            assert inventory["routes"][task.value] == name
            assert inventory["running"]["routes"][task.value] == [name]
        assert scene.profiles.read_bytes() == original

        before = len(scene.vendor.requests)
        for task in tasks:
            with pytest.raises(ValueError, match="tools"):
                await _run(scene.app.models, task)
        assert len(scene.vendor.requests) == before

        await scene.admin("model edit main timeout_seconds 12")
        edited = scene.profiles.read_bytes()
        profiles = tomllib.loads(edited.decode())["profiles"]
        assert profiles["main"]["timeout_seconds"] == 12
        assert profiles[name] == old["profiles"][name]
        for task in tasks:
            await scene.admin(f"model route {task.value} {other}")
            assert scene.profiles.read_bytes() == edited

        await scene.admin(f"model edit {name} structured_output_mode text_json")
        fixed = tomllib.loads(scene.profiles.read_text())
        assert fixed["profiles"][name] == {
            **old["profiles"][name],
            "structured_output_mode": "text_json",
        }
        assert fixed["routes"] == old["routes"]
        scene.models[f"{name}-model"] = _reply
        for task in tasks:
            await _run(scene.app.models, task)
        requests = [(r["body"]["model"], _mode(r["body"])) for r in scene.vendor.requests[before:]]
        assert requests == [(f"{name}-model", "text_json")] * 2
        (repaired,) = await scene.say("再次检查记忆设置", ["model inventory"])
        assert repaired["missing_capabilities"] == {}
        RESULTS["legacy_memory_repair"] = {
            "missing_before": missing,
            "missing_after": repaired["missing_capabilities"],
            "original": saved["structured_output_mode"],
            "undispatched": [task.value for task in tasks],
            "unrelated_timeout": profiles["main"]["timeout_seconds"],
            "rejected_destination": other,
            "repaired": dict(zip(tasks, requests, strict=True)),
        }
