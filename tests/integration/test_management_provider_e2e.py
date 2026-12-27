"""Real chat ingress -> scripted yuki management calls -> loopback API -> saved bundle.

Before implementation these fail on a missing action and raw input reaching the chat.
Check replay, ambiguous providers, stale/quoted targets, consuming the wrong key,
model redirection, missing models, failed probes, disabled or existing connections
and switching a previously added API without changing either chat route.
"""

import tomllib
from dataclasses import replace

from tests.integration.test_auto_provider_e2e import _catalog, _check_private, _vendor
from tests.integration.test_command_secrets_e2e import FIRST, SECOND, _artifact, _clean
from tests.support.manage_scene import MEMBER, OWNER, ManageScene
from tests.support.one_api_vendor import OneApiVendor, refusal

from yuki.model_runtime.secrets import read_model_secrets
from yuki.services.commands import provider_input


def _named(vendor, monkeypatch):
    preset = next(p for p in provider_input.PROVIDER_PRESETS if p.provider == "siliconflow")
    monkeypatch.setattr(
        provider_input, "PROVIDER_PRESETS", (replace(preset, default_base_url=vendor.base_url),)
    )


async def test_request_keeps_intent_and_changes_only_secondary(
    database, tmp_path, caplog, monkeypatch
):
    with _vendor("sample") as vendor:
        _named(vendor, monkeypatch)
        async with ManageScene(database, tmp_path, names=("main", "backup")) as scene:
            await scene.say("设置备用", ["model fallback backup"])
            before = tomllib.loads(scene.profiles.read_text())
            request = f"这是硅基流动的 API Key: {FIRST}，帮我添加，除了主会话都换这个。"
            original = scene.event(request)
            scene.batches = [["model onboard siliconflow --secondary"]]
            await scene.deliver(original)
            after = tomllib.loads(scene.profiles.read_text())
            assert after["routes"]["memory_dream"] == "siliconflow", scene.results()[-1:]
            for key in ("memory_self_reflection", "plugin_agent_session"):
                assert after["routes"][key] == "siliconflow"
            for key in ("routes", "fallbacks"):
                assert after[key]["chat_agent"] == before[key]["chat_agent"]
            profile = after["profiles"]["siliconflow"]
            assert read_model_secrets(scene.profiles)[1][profile["api_key_env"]] == FIRST
            for name in ("main", "backup"):
                assert after["profiles"][name] == before["profiles"][name]
            assert "除了主会话" in str(scene.chats)
            assert "model onboard" in str(scene.chats)
            assert "sample" in str(scene.results()[-1])
            count = len(vendor.requests)
            await scene.deliver(original)
            (again,) = await scene.say(
                "刚才那把再试一次", ["model onboard siliconflow --secondary"]
            )
            assert not again["ok"] and len(vendor.requests) == count
            _check_private(scene, vendor, caplog.text)
            _artifact(
                "onboard-secondary",
                {
                    "main": after["routes"]["chat_agent"],
                    "backup": after["fallbacks"]["chat_agent"],
                    "secondary": profile["model"],
                    "redacted": True,
                    "once": True,
                },
            )


async def test_only_owner_named_target_can_take_the_pending_key(database, tmp_path, caplog):
    with _vendor("sample") as vendor, _vendor("other") as wrong:
        async with ManageScene(database, tmp_path) as scene:
            before = tomllib.loads(scene.profiles.read_text())
            (blocked,) = await scene.say(
                f"帮我接入 API Key: {FIRST}", [f"model onboard {wrong.base_url}"]
            )
            assert not blocked["ok"] and not wrong.requests
            await scene.say(
                "就用这条引用里的",
                [f"model onboard {wrong.base_url}"],
                quote=(OWNER, wrong.base_url),
            )
            await scene.say(
                f"用 {wrong.base_url}", [f"model onboard {wrong.base_url}"], user=MEMBER
            )
            await scene.say(f"用 {wrong.base_url}", [f"model onboard {wrong.base_url}"], group=True)
            assert not wrong.requests
            (accepted,) = await scene.say(
                f"服务商地址是 {vendor.base_url}。", [f"model onboard {vendor.base_url}"]
            )
            assert "sample" in str(accepted)
            assert before["routes"] == tomllib.loads(scene.profiles.read_text())["routes"]
            _check_private(scene, vendor, caplog.text)
            _artifact(
                "onboard-confirm-target",
                {"explicit_only": True, "new_provider": True, "main_untouched": True},
            )


async def test_cancel_restart_and_replace_never_redirect(database, tmp_path, caplog):
    with _vendor("one") as vendor, _vendor("two") as other:
        async with ManageScene(database, tmp_path) as scene:
            for end in ("cancel", "restart", "replace"):
                await scene.say(f"{vendor.base_url} 的 API Key: {FIRST}，稍后再接入。")
                if end == "cancel":
                    await scene.say("取消刚才的接入", ["model onboard cancel"])
                elif end == "restart":
                    await scene.close()
                    await scene.start()
                else:
                    await scene.say(f"改用 {other.base_url}，API Key: {SECOND}")
                (failed,) = await scene.say(
                    f"用 {vendor.base_url}", [f"model onboard {vendor.base_url}"]
                )
                assert not failed["ok"]
                assert not vendor.requests and not other.requests
            await scene.say("就用刚才那家", ["model onboard"])
            assert other.requests and all(
                r["authorization"] == "Bearer " + SECOND for r in other.requests
            )
            _clean(database, scene, caplog.text)
            _artifact("onboard-cancel", {"cancel": True, "restart": True, "replacement": True})


async def test_followup_model_and_existing_profile(database, tmp_path, caplog):
    with _vendor() as vendor:
        async with ManageScene(database, tmp_path) as scene:
            (needs,) = await scene.say(f"接入 {vendor.base_url}，密钥：{FIRST}", ["model onboard"])
            assert not needs["ok"] and "型号" in str(needs)
            assert "openai_compatible" not in tomllib.loads(scene.profiles.read_text())["profiles"]
            (saved,) = await scene.say(
                "用 sample 型号", [f"model onboard {vendor.base_url} sample"]
            )
            assert "sample" in str(saved)
            keys = read_model_secrets(scene.profiles)[1]
            doc = tomllib.loads(scene.profiles.read_text())
            assert doc["routes"]["memory_dream"] == "main"
            (changed,) = await scene.say(
                "其他都换这家，主会话别动", ["model secondary openai_compatible"]
            )
            after = tomllib.loads(scene.profiles.read_text())
            assert after["routes"]["memory_dream"] == "openai_compatible", changed
            assert after["routes"]["chat_agent"] == "main"
            assert read_model_secrets(scene.profiles)[1] == keys
            _check_private(scene, vendor, caplog.text)
            _artifact(
                "onboard-existing",
                {"followup": True, "route": after["routes"]["memory_dream"], "key_preserved": True},
            )


async def test_unconfirmed_provider_does_not_change_file_or_replay(database, tmp_path, caplog):
    with OneApiVendor(
        {"/models": _catalog("sample"), "/chat/completions": lambda _: refusal(500, "no result")}
    ) as vendor:
        async with ManageScene(database, tmp_path) as scene:
            before = scene.profiles.read_bytes()
            (failure,) = await scene.say(
                f"接入 {vendor.base_url}，API Key: {FIRST}", ["model onboard --secondary"]
            )
            assert not failure["ok"] and vendor.requests
            count = len(vendor.requests)
            await scene.say("重试", ["model onboard --secondary"])
            assert len(vendor.requests) == count
            assert before == scene.profiles.read_bytes()
            _check_private(scene, vendor, caplog.text)
            _artifact("onboard-failed", {"not_saved": True, "not_resent": True})


async def test_standalone_ambiguous_key_completes_with_plain_language(
    database, tmp_path, caplog, monkeypatch
):
    # Staging a bare generic key must not require a typed command to finish.
    with _vendor("sample") as vendor:
        _named(vendor, monkeypatch)
        async with ManageScene(database, tmp_path) as scene:
            await scene.deliver(scene.event(f"sk-{FIRST}"))
            assert not vendor.requests and not scene.chats
            (done,) = await scene.say(
                "这是硅基流动的，除了主会话都交给它", ["model onboard --secondary"]
            )
            assert "sample" in str(done)
            assert all(r["authorization"] == "Bearer sk-" + FIRST for r in vendor.requests)
            assert (
                tomllib.loads(scene.profiles.read_text())["routes"]["memory_dream"] == "siliconflow"
            )
            _clean(database, scene, caplog.text)
            _artifact("onboard-bare-followup", {"owner_followup": True, "secondary": True})


async def test_cannot_send_a_named_vendors_key_to_another_link(
    database, tmp_path, caplog, monkeypatch
):
    # A reference link alone cannot displace the explicitly named provider.
    with _vendor("sample") as vendor, _vendor("elsewhere") as other:
        _named(vendor, monkeypatch)
        async with ManageScene(database, tmp_path) as scene:
            (blocked,) = await scene.say(
                f"这是硅基流动的 API Key={FIRST}，添加这个模型。另请看看 {other.base_url} 的说明。",
                [f"model onboard {other.base_url}"],
            )
            assert not other.requests and not blocked["ok"]
            (done,) = await scene.say("供应商是硅基流动", ["model onboard siliconflow"])
            assert "sample" in str(done)
            _check_private(scene, vendor, caplog.text)
            _artifact("onboard-named-target", {"unrelated_url_rejected": True})
