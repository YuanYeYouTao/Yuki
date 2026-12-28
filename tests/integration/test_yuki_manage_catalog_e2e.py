"""E2E: every registered management command is documented, small to read and really runs (#955).

The real application, its real registry of commands and settings, one owner. Sizes go to
``test-results/yuki-manage-catalog-e2e.json``.

Failure cases written before the implementation:

L1  a help layer, the tool declaration or a search reply is over its limit;
L2  a family has no handler or a handler no family; an irreversible command cannot say
    what it affects;
L3  a command's own example is not understood by its own handler, or ends in a raw error;
    an example requiring the caller's own text omits it from help or fails to commit;
L4  a setting category has no plain name;
L5  help or usage of one command shows the help of others;
L6  a command open to everybody changes something, or is refused to a member.

Reproduce: ``uv run pytest -q tests/integration/test_yuki_manage_catalog_e2e.py``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.admin.config_registry import CATEGORY_NAMES
from yuki.services.commands.catalog import FAMILIES, help_text, parse, written
from yuki.web.page_extractor import DirectPageExtractor

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "yuki-manage-catalog-e2e.json"
RESULTS: dict[str, Any] = {}
COMMANDS = [(owner, command) for owner in FAMILIES for command in owner.commands]


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "suite": "tests/integration/test_yuki_manage_catalog_e2e.py",
        "suite_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "scenarios": RESULTS,
    }
    ARTIFACT.write_text(
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


@pytest.fixture
async def scene(database, tmp_path):
    async with ManageScene(database, tmp_path) as current:
        yield current


async def test_every_layer_stays_small(scene):
    tools = await scene.app.chat.main_contract.definitions()
    (tool,) = [item for item in tools if item.name == "yuki"]
    declared = json.dumps(
        {"name": tool.name, "description": tool.description, "parameters": tool.parameters},
        ensure_ascii=False,
    )
    assert len(declared) <= 600, len(declared)
    assert len(help_text("")) <= 800
    families = {owner.name: len(help_text(owner.name)) for owner in FAMILIES}
    assert max(families.values()) <= 1200, families
    commands = {
        f"{owner.name} {command.name}": help_text(f"{owner.name} {command.name}")
        for owner, command in COMMANDS
    }
    assert max(map(len, commands.values())) <= 800
    for owner, command in COMMANDS:
        text = commands[f"{owner.name} {command.name}"]
        assert text.count("用法：") == 1 and text.count("例子：") == 1
        assert written(owner, command, command.example) in text
        if command.example_message:
            assert command.example_message in text
    found = await scene.say("找找", ["search 模型 记忆 插件 配置 任务 群 账号 怎么 修改 查看"])
    assert len(found[0]["output"]) <= 1200
    RESULTS["L1_sizes"] = {
        "declaration": len(declared),
        "help": len(help_text("")),
        "help_family_max": max(families.values()),
        "help_command_max": max(map(len, commands.values())),
        "commands": len(COMMANDS),
    }


async def test_registrations_and_handlers_match(scene):
    running = scene.app.command_service.management.commands
    assert set(running.handlers) == {owner.name for owner in FAMILIES}
    irreversible = {owner.name for owner, command in COMMANDS if command.irreversible}
    assert irreversible == set(running.impacts)
    registry = scene.app.runtime_config.registry
    assert {spec.category for spec in registry.list()} == set(CATEGORY_NAMES)
    for owner, command in COMMANDS:
        assert not (command.who == "everyone" and command.changes), command.name
        assert not (command.who == "everyone" and command.private), command.name
        parsed = parse(written(owner, command, command.example))
        assert parsed.command is command, command.name


async def test_every_example_runs(scene, monkeypatch):
    """Refusals name the missing object; none is a usage error or a raw exception."""
    # Keep the model on loopback. Neither the release nor the sample SKILL.md needs a live host.
    send = httpx.AsyncClient.send

    async def public(*args):
        return ["93.184.216.34"]

    async def local(client, request, **kwargs):
        if request.url.host == "127.0.0.1":
            return await send(client, request, **kwargs)
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"tag_name": "v0.0.1"}, request=request)
        assert request.extensions["original_url"] == "https://example.org/weekly/SKILL.md"
        return httpx.Response(
            200, text="---\nname: weekly\ndescription: 每周总结\n---\n整理日历。", request=request
        )

    monkeypatch.setattr(DirectPageExtractor, "_resolve_host", public)
    monkeypatch.setattr(httpx.AsyncClient, "send", local)
    answers = {}
    receipts = {}
    for owner, command in COMMANDS:
        line = written(owner, command, command.example)
        in_group = "current" in line
        shown = await scene.say(command.example_message or "试一下", [line], group=in_group)
        if in_group and not shown:
            await scene.say("开回来", [f"group {scene.space} enable"])
            continue
        (result,) = shown
        if command.example_message:
            assert result["success"], (line, result)
            receipts[f"{owner.name} {command.name}"] = {
                "resource_id": result["resource_id"],
                "revision": result["revision"],
            }
        error = result.get("error")
        if error == "usage":  # The example's plugin, profile or number is not in this scene.
            assert result["message"].startswith("没有"), (line, result)
        assert error not in {"unknown_command", "tool_failed", "capability_denied"}, (line, result)
        answers[f"{owner.name} {command.name}"] = error or "ok"
    opened = [(owner, command) for owner, command in COMMANDS if command.who == "everyone"]
    for owner, command in opened:
        line = written(owner, command, command.example)
        (result,) = await scene.say("看一下", [line], user=MEMBER, group=True)
        assert result.get("error") not in {"superuser_required", "own_message_required"}, line
    RESULTS["L3_examples"] = answers
    RESULTS["L3_receipts"] = receipts
    RESULTS["L6_open_to_everyone"] = [f"{owner.name} {command.name}" for owner, command in opened]
