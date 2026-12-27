"""Model discovery from chat. Failure cases written before the command:
- A member, unknown profile, supplied endpoint or invalid page causes an upstream request.
- Listing costs a generation, changes the saved configuration, or drops opaque IDs on later pages.
- A refused, malformed or empty catalog looks like a working model or leaks the response body.
- A signed-out plan goes to another account, or signing in reveals hidden models or credentials.

Reproduce with pytest -q tests/integration/test_yuki_model_discover_e2e.py.
"""

import json
from pathlib import Path

import tomlkit
from tests.integration.test_chatgpt_plan_e2e import SECRET, _openai, _plan, _signed_in
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.services.commands.results import PAGE


def _save(case: str, **facts: object) -> None:
    text = json.dumps(facts, ensure_ascii=False, indent=2, sort_keys=True)
    assert SECRET not in text
    root = Path("test-results/yuki-model-discover")
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{case}.json").write_text(text + "\n", encoding="utf-8")


async def test_saved_api_only_lists_and_pages_real_ids(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        original = scene.profiles.read_bytes()
        (denied,) = await scene.say("有哪些模型", ["model discover main"], user=MEMBER)
        assert denied["error"] == "superuser_required"
        for argument in ("", "missing", "https://other.invalid/v1", "main 0", "main 2 extra"):
            answer = await scene.admin(f"model discover {argument}")
            assert "操作未完成" in answer
        assert all(item["method"] != "GET" for item in scene.vendor.requests)

        items = [{"id": f"vendor/test@{n:03d}"} for n in range(PAGE + 1)]
        scene.vendor.files["/v1/models"] = json.dumps({"data": items}).encode()
        (first,) = await scene.say("查查 main 有哪些模型", ["model discover main"])
        page = first["output"]
        assert items[0]["id"] in page and items[-1]["id"] not in page
        assert "model discover main 2" in page
        second = await scene.admin("model discover main 2")
        assert items[-1]["id"] in second and "下一页" not in second
        assert "/ai admin model discover main 2" in await scene.admin("model discover main")

        del scene.vendor.files["/v1/models"]
        (unsupported,) = await scene.say("再查一次", ["model discover main"])
        assert unsupported["error"] == "model_discovery_unsupported"
        scene.vendor.files["/v1/models"] = SECRET.encode()
        (malformed,) = await scene.say("查一下", ["model discover main"])
        assert malformed["error"] == "model_discovery_protocol"
        scene.vendor.files["/v1/models"] = b'{"data":[]}'
        empty = await scene.admin("model discover main")
        assert "没有列出" in empty
        assert not scene.probes and scene.profiles.read_bytes() == original
        assert SECRET not in str(scene.chats)
        _save(
            "api",
            first=page,
            second=second,
            denied=denied,
            unsupported=unsupported,
            malformed=malformed,
            empty=empty,
        )


async def test_saved_plan_lists_only_offered_models(database, tmp_path, monkeypatch):
    async with _openai(monkeypatch) as server:
        plan = _plan(server).model_dump(mode="json", exclude_none=True, exclude={"id", "headers"})
        extra = tomlkit.dumps({"oauth_accounts": {"main": {}}, "profiles": {"plan": plan}})
        async with ManageScene(database, tmp_path, extra=extra) as scene:
            original = scene.profiles.read_bytes()
            (signed_out,) = await scene.say("看看订阅", ["model discover plan"])
            assert signed_out["error"] == "model_discovery_authentication"
            assert not server.bearers
            await _signed_in(server, tmp_path)
            listed = await scene.admin("model discover plan")
            assert "gpt-6.3-astra" in listed and "internal" not in listed
            assert server.bearers == [f"Bearer {SECRET}access-1"]
            assert not server.bodies and scene.profiles.read_bytes() == original
            _save("plan", signed_out=signed_out, listed=listed)
