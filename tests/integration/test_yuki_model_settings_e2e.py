"""Chat model settings using the live command parser and local HTTP/OAuth providers.

Failures to catch before implementing:
* Inspect, options, audit or command output reveal endpoint, headers, environment values or account.
* Writes bypass person/private checks, ignore required fields, silently change unrelated options,
  or roll an unavailable protocol onto a working chat model.
* Reset cannot remove a token limit, loses vendor defaults, sends stale wire controls after restart,
  or its inverse fails to restore saved overrides.
* A newly registered vendor overwrites an existing profile or redirects an existing credential.
* Changing the billing week drops the cap, new rate or account. Unpriced models cannot be
  registered under a cap. Unauthenticated accounts are accepted. Failed changes partially apply.

Run uv run --extra dev pytest -q tests/integration/test_yuki_model_settings_e2e.py
Evidence in test-results/yuki-model-settings/*.json.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import tomlkit
from tests.integration.test_chatgpt_plan_e2e import _callback, _openai, _signed_in
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.model_runtime.provider_presets import chatgpt_plan_profiles


def save(name, **facts):
    root = Path("test-results/yuki-model-settings")
    root.mkdir(exist_ok=True, parents=True)
    (root / f"{name}.json").write_text(
        json.dumps(facts, indent=2, ensure_ascii=False, sort_keys=True, default=str) + "\n"
    )


def document(scene):
    return tomllib.loads(scene.profiles.read_text())


async def test_inspect_edit_reset_and_restore_survive_reload(database, tmp_path, monkeypatch):
    monkeypatch.setenv("PRIVATE_MODEL_SETTING", "hidden-vendor-model")
    extra = """
model_env = "PRIVATE_MODEL_SETTING"
headers = { X-Private = "only-vendor" }
wire_options = { send_tool_choice = false }
"""
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        (initial, options) = await scene.say("查配置", ["model inspect main", "model options main"])
        assert initial["model"] == "env"
        assert initial["default_max_output_tokens"] == 2048
        assert initial.get("context_window_tokens") is None, initial
        assert json.loads(await scene.admin("model inspect main"))["context_window_tokens"] is None
        assert "token_field" in str(options) and "structured_output_mode" in str(options)
        for private in [
            "only-vendor",
            "PRIVATE_MODEL_SETTING",
            "hidden-vendor-model",
            scene.vendor.base_url,
        ]:
            assert private not in str([initial, options])
        await scene.admin("model edit main context_window_tokens 200000")
        await scene.admin("model edit main max_input_tokens 160000")
        await scene.admin("model edit main capabilities tools,structured_output,image_input")
        await scene.admin("model edit main structured_output_mode json_schema")
        await scene.admin("model edit main token_field max_completion_tokens")
        await scene.admin("model edit main reasoning enable_thinking")
        await scene.admin("model edit main thinking_budget_tokens 2048")
        await scene.say("测试新请求")
        sent = scene.chats[-1]
        assert sent["max_completion_tokens"] == 2048 and "max_tokens" not in sent
        assert sent["thinking_budget"] == 2048 and "reasoning_effort" not in sent
        (reset,) = await scene.say("去掉上限", ["model unset main max_input_tokens"])
        assert "max_input_tokens" not in document(scene)["profiles"]["main"]
        await scene.admin(reset["change"]["undo"].removeprefix("/ai admin "))
        assert document(scene)["profiles"]["main"]["max_input_tokens"] == 160000
        for field in ("reasoning", "thinking_budget_tokens", "max_input_tokens", "token_field"):
            await scene.admin(f"model unset main {field}")
        await scene.close()
        await scene.start()
        (after,) = await scene.say("检查重启后配置", ["model inspect main"])
        assert after["context_window_tokens"] == 200000 and after.get("max_input_tokens") is None
        assert after["structured_output_mode"] == "json_schema"
        assert "image_input" in after["capabilities"]
        assert after["wire_options"]["send_tool_choice"] is False
        assert scene.chats[-1]["max_tokens"] == 2048 and "thinking_budget" not in scene.chats[-1]
        assert document(scene)["profiles"]["main"]["wire_options"] == {"send_tool_choice": False}
        save("inspect-reset", initial=initial, options=options, after=after)


async def test_only_compatible_settings_apply_and_live_protocol_is_probed(database, tmp_path):
    async with ManageScene(database, tmp_path, names=("main", "other")) as scene:
        await scene.admin("model edit other protocol gemini")
        (options,) = await scene.say("查协议", ["model options other"])
        assert "budget" in str(options) and "token_field" not in str(options)
        await scene.admin("model edit other reasoning budget")
        await scene.admin("model edit other thinking_budget_tokens 8192")
        assert (
            document(scene)["profiles"]["other"]["wire_options"]["thinking_budget_tokens"] == 8192
        )
        before = scene.profiles.read_bytes()
        denied = await scene.say(
            "越权",
            ["model unset main reasoning_effort", "model edit main reasoning builtin"],
            user=MEMBER,
        )
        assert all(item["error"] == "superuser_required" for item in denied)
        invalid = [
            "model unset main model",
            "model unset main default_max_output_tokens",
            "model edit other token_field max_tokens",
            "model edit main capabilities image_input",
            "model edit main reasoning budget",
            "model edit other capabilities unknown",
            "model edit main protocol gemini",
            "model inspect missing",
            "model edit main structured_output_mode invalid",
            "model unset main api_key_env",
        ]
        refused = await scene.say("不兼容的选项", invalid)
        assert len(refused) == len(invalid) and all(item.get("ok") is False for item in refused)
        assert scene.profiles.read_bytes() == before
        save("invalid", options=options, refused=len(refused), denied=len(denied))


async def test_new_vendor_presets_and_keyless_local_endpoint(database, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-key")
    async with ManageScene(database, tmp_path) as scene:
        (presets,) = await scene.say("有哪些服务商", ["model provider"])
        assert "openai" in str(presets)
        (new,) = await scene.say(
            "增加本地模型",
            [f"model provider local custom test chat_completions {scene.vendor.base_url}"],
        )
        assert new["success"] and scene.vendor.base_url not in str(new)
        local = document(scene)["profiles"]["local"]
        assert not local.get("api_key_env") and not local.get("headers")
        assert not local["capabilities"]
        await scene.admin("model edit local capabilities tools")
        await scene.admin("model test local")
        assert scene.probes[-1]["model"] == "test"
        (added,) = await scene.say("接入预设", ["model provider extra openai sample"])
        assert added["success"]
        assert document(scene)["profiles"]["extra"]["provider"] == "openai"
        await scene.admin(added["change"]["undo"].removeprefix("/ai admin "))
        assert "extra" not in document(scene)["profiles"]
        before = scene.profiles.read_bytes()
        denied = await scene.say(
            "错误的命令",
            [
                "model provider main openai x",
                "model provider bad unknown test",
                "model provider bad custom test chat_completions https://private:secret@localhost/v1",
                "model provider bad custom test chat_completions https://localhost/v1?key=secret",
            ],
        )
        assert len(denied) == 4 and all(item.get("ok") is False for item in denied)
        assert scene.profiles.read_bytes() == before
        save("new-vendor", model=local["model"], profile=new["change"]["what"], refused=len(denied))


async def test_account_schedule_rates_and_authenticated_rebinding(database, tmp_path, monkeypatch):
    async with _openai(monkeypatch) as server:
        accounts = await _signed_in(server, tmp_path)
        await accounts.complete("next_plan", _callback(server, await accounts.begin("next_plan")))
        plan = chatgpt_plan_profiles()[0]
        extra = tomlkit.dumps(
            {
                "oauth_accounts": {
                    "main": {"weekly_credit_limit": 100},
                    "next_plan": {},
                    "signedout": {},
                },
                "profiles": {"plan": {**plan, "oauth_account": "main"}},
            }
        )
        async with ManageScene(database, tmp_path, extra=extra) as scene:
            await scene.admin("model account main wed 13:15 America/Los_Angeles")
            policy = document(scene)["oauth_accounts"]["main"]
            assert policy["weekly_credit_limit"] == 100 and policy["week_starts_on"] == "wed"
            assert str(policy["week_starts_at"]) == "13:15:00"
            assert policy["timezone"] == "America/Los_Angeles"
            await scene.admin("model rates plan 12 1.25 24 new-id")
            selected = document(scene)["profiles"]["plan"]
            assert selected["model"] == "new-id"
            assert selected["credit_rates"] == {"input": 12, "cached_input": 1.25, "output": 24}
            (bound,) = await scene.say("改用另一个账户", ["model bind plan next_plan"])
            assert document(scene)["profiles"]["plan"]["oauth_account"] == "next_plan"
            await scene.admin("model test plan")
            assert server.bodies[-1]["model"] == "new-id"
            status = await scene.admin("model plan")
            assert "active" in status and "next_plan" in status
            assert "本地" in status and "https://chatgpt.com/settings/usage" in status
            public = await scene.admin("model plan", group=True)
            assert "next_plan" not in public and "active" not in public
            await scene.admin(bound["change"]["undo"].removeprefix("/ai admin "))
            assert document(scene)["profiles"]["plan"]["oauth_account"] == "main"
            before = scene.profiles.read_bytes()
            await scene.admin("model bind plan next_plan", group=True)
            denied = await scene.say(
                "错误命令",
                [
                    "model account main mon 12:15 Mars/Nowhere",
                    "model account main foo 25:30 UTC",
                    "model rates plan -1 0 1",
                    "model bind plan signedout",
                    "model bind main next_plan",
                    "model rates main 1 2 3",
                    "model rates plan inf 2 3",
                ],
            )
            assert len(denied) == 7 and all(item.get("ok") is False for item in denied)
            assert scene.profiles.read_bytes() == before
            save("plan", schedule=policy, rates=selected["credit_rates"], refused=len(denied))


async def test_fresh_signin_can_create_and_undo_first_plan_without_bootstrap_file(
    database, tmp_path, monkeypatch
):
    # An OAuth login has no TOML section yet. It must work immediately, preserve its
    # login when undone, and never send a paid check before validating the rate policy.
    async with _openai(monkeypatch) as server:
        store = await _signed_in(server, tmp_path)
        await store.complete("fresh", _callback(server, await store.begin("fresh")))
        async with ManageScene(database, tmp_path) as scene:
            model = chatgpt_plan_profiles()[0]["model"]
            command = f"model provider personal subscription {model} main"
            (created,) = await scene.say("创建订阅模型", [command])
            saved = document(scene)
            assert saved["profiles"]["personal"]["oauth_account"] == "main"
            assert "main" in saved["oauth_accounts"]
            assert not server.bodies
            await scene.admin(created["change"]["undo"].removeprefix("/ai admin "))
            assert "main" not in document(scene).get("oauth_accounts", {})
            assert "active" in await scene.admin("model plan")
            await scene.admin(command)
            (bound,) = await scene.say("改用刚登录的账户", ["model bind personal fresh"])
            assert document(scene)["profiles"]["personal"]["oauth_account"] == "fresh"
            await scene.admin(bound["change"]["undo"].removeprefix("/ai admin "))
            assert "fresh" not in document(scene)["oauth_accounts"]
            (schedule,) = await scene.say("设重置日", ["model account fresh tue 04:00 UTC"])
            assert document(scene)["oauth_accounts"]["fresh"]["week_starts_on"] == "tue"
            await scene.admin(schedule["change"]["undo"].removeprefix("/ai admin "))
            before = scene.profiles.read_bytes()
            errors = await scene.say(
                "参数有误",
                [
                    "model limit main inf",
                    "model account main sat 12:00Z UTC",
                    "model edit personal image_aspect portrait",
                    "model provider unpaid subscription demo missing",
                ],
            )
            assert all(item.get("ok") is False for item in errors)
            assert scene.profiles.read_bytes() == before and not server.bodies
            await scene.admin("model test personal")
            assert server.bodies[-1]["model"] == model
            save("first-plan", model=model, refused=len(errors), requests=len(server.bodies))


async def test_reset_rates_and_audit_while_connection_restart_is_pending(
    database, tmp_path, monkeypatch
):
    # The local rate card should be recoverable independently of undo. A pending
    # non-chat restart must not allow saving a preset that cannot start next time.
    async with _openai(monkeypatch) as server:
        await _signed_in(server, tmp_path)
        preset = chatgpt_plan_profiles()[0]
        async with ManageScene(database, tmp_path) as scene:
            await scene.admin(f"model provider p subscription {preset['model']} main")
            await scene.admin("model rates p 13 7 45")
            await scene.admin("model account main thu 13:15 UTC")
            history = await scene.admin("changes model")
            assert "13:15" in history and "45" in history
            await scene.admin("model rates p auto")
            assert document(scene)["profiles"]["p"]["credit_rates"] == preset["credit_rates"]
            assert "不发送温度" in await scene.admin("model edit p default_temperature 0.8")
            await scene.admin("model connection add vision main example")
            assert document(scene)["vision"]["enabled"]
            monkeypatch.delenv("OPENAI_API_KEY", raising=False)
            before = scene.profiles.read_bytes()
            await scene.admin("model provider fail openai example")
            assert scene.profiles.read_bytes() != before and not server.bodies
            save("rate-card", preset=preset["credit_rates"], missing_key_saved=True)
