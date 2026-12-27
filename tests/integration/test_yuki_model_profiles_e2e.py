"""Model management from real chat events, with a local vendor and synthetic credentials.

Failure cases specified before implementing add/edit/delete:
* A new name overwrites a profile, a missing source works, or a non-owner writes anything.
* Cloning resolves the original's environment overrides or discloses the endpoint or key.
  The server-only headers are dropped or disclosed. A changed model ID is ignored after reload.
* Editing credentials, endpoint or a provider through a model edit redirects the stored key.
* Deletion skips confirmation, removes a referenced profile, or removes an edited namesake.
* A different ChatGPT plan model keeps the old credits or loses the account or its cap.

Reproduce with uv run pytest -q tests/integration/test_yuki_model_profiles_e2e.py
Evidence is written to test-results/yuki-model-profiles-e2e.json.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
import tomlkit
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.model_runtime.provider_presets import chatgpt_plan_profiles

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results/yuki-model-profiles-e2e.json"
RESULTS: dict[str, Any] = {}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    evidence = {
        "suite": "tests/integration/test_yuki_model_profiles_e2e.py",
        "suite_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "scenarios": RESULTS,
    }
    ARTIFACT.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _saved(scene: ManageScene) -> dict[str, Any]:
    return tomllib.loads(scene.profiles.read_text(encoding="utf-8"))


async def test_add_edit_reload_and_use_existing_connection(database, tmp_path, monkeypatch):
    token = "synthetic-local-key"
    marker = "synthetic-vendor-header"
    monkeypatch.setenv("PROFILE_TEST_KEY", token)
    monkeypatch.setenv("PROFILE_TEST_MODEL", "environment-model")
    async with ManageScene(database, tmp_path, names=("main", "spare")) as scene:
        monkeypatch.setenv("PROFILE_TEST_ENDPOINT", scene.vendor.base_url)
        doc = _saved(scene)
        source = doc["profiles"]["spare"]
        source.update(
            model_env="PROFILE_TEST_MODEL",
            base_url_env="PROFILE_TEST_ENDPOINT",
            api_key_env="PROFILE_TEST_KEY",
            headers={"X-Vendor-Feature": marker},
        )
        scene.profiles.write_text(tomlkit.dumps(doc), encoding="utf-8")
        added, edited, tuned = await scene.say(
            "用备用连接加一个新模型，然后改型号和思考程度",
            [
                "model add copy spare org/new",
                "model edit copy model org/next",
                "model edit copy reasoning_effort high",
            ],
        )
        for reply in (added, edited, tuned):
            assert reply.get("change"), reply
            assert token not in str(reply) and scene.vendor.base_url not in str(reply)
            assert marker not in str(reply)
        saved = _saved(scene)
        copy = saved["profiles"]["copy"]
        assert saved["profiles"]["spare"]["model_env"] == "PROFILE_TEST_MODEL"
        assert copy["model"] == "org/next" and "model_env" not in copy
        assert copy["headers"] == source["headers"] == saved["profiles"]["spare"]["headers"]
        assert copy["api_key_env"] == source["api_key_env"]
        assert copy["base_url_env"] == source["base_url_env"]
        assert copy["reasoning_effort"] == "high"
        assert saved["routes"] == doc["routes"] and not scene.probes
        assert token not in scene.profiles.read_text(encoding="utf-8")
        listed = await scene.admin("model list")
        assert "org/next" in listed and marker not in listed and token not in listed
        await scene.close()
        await scene.start()
        shown = await scene.admin("model use copy")
        assert _saved(scene)["routes"]["chat_agent"] == "copy", shown
        (probe,) = scene.probes
        assert probe["model"] == "org/next" and probe["reasoning_effort"] == "high"
        assert probe["tools"]
        assert scene.vendor.requests[-1]["authorization"] == f"Bearer {token}"
        assert token not in shown and marker not in shown
        RESULTS["api"] = {
            "probed_after_restart": probe["model"],
            "effort": probe["reasoning_effort"],
            "original_credential_used": True,
            "headers_preserved_privately": True,
        }


async def test_invalid_changes_and_member_requests_do_not_write(database, tmp_path):
    async with ManageScene(database, tmp_path, names=("main", "spare")) as scene:
        before = scene.profiles.read_bytes()
        denied = await scene.say(
            "改配置",
            ["model add new main x", "model edit spare model x", "model delete spare"],
            user=MEMBER,
        )
        assert len(denied) == 3 and all(item["error"] == "superuser_required" for item in denied)
        commands = [
            "model add main spare x",
            "model add new unknown x",
            "model edit unknown model x",
            "model edit spare base_url https://not-a-vendor.invalid",
            "model edit spare api_key_env OTHER",
            "model edit spare model_env OTHER",
            "model edit spare provider other",
            "model edit spare oauth_account other",
        ]
        refused = await scene.say("检查这些模型配置", commands)
        assert len(refused) == len(commands)
        assert all(reply.get("ok") is False for reply in refused), refused
        assert scene.profiles.read_bytes() == before and not scene.probes
        RESULTS["refused"] = {"member": len(denied), "invalid": len(refused)}


async def test_delete_requires_confirmation_and_preserves_references(database, tmp_path):
    async with ManageScene(database, tmp_path, names=("main", "spare", "unused")) as scene:
        await scene.admin("model route memory_dream main spare")
        before = scene.profiles.read_bytes()
        for name in ("main", "spare"):
            (reply,) = await scene.say("删除配置", [f"model delete {name}"])
            if "confirm" in reply:
                await scene.say(f"确认 {reply['confirm']}")
            else:
                assert reply["ok"] is False
            assert scene.profiles.read_bytes() == before
        (pending,) = await scene.say("删除不用的模型", ["model delete unused"])
        assert pending["status"] == "confirmation_required"
        assert scene.profiles.read_bytes() == before
        # Another administrator updates that name after the preview, before confirmation.
        doc = _saved(scene)
        doc["profiles"]["unused"]["model"] = "replacement"
        scene.profiles.write_text(tomlkit.dumps(doc), encoding="utf-8")
        revised = scene.profiles.read_bytes()
        await scene.say(f"确认 {pending['confirm']}")
        assert scene.profiles.read_bytes() == revised
        (again,) = await scene.say("再确认删除新的这一份", ["model delete unused"])
        assert again["status"] == "confirmation_required"
        await scene.say(f"确认 {again['confirm']}")
        saved = _saved(scene)
        assert "unused" not in saved["profiles"]
        assert saved["fallbacks"]["memory_dream"] == ["spare"]
        assert "unused" not in await scene.admin("model list")
        RESULTS["delete"] = {
            "confirmed": True,
            "fallback_preserved": True,
            "stale_preview_refused": True,
        }


async def test_plan_model_changes_use_the_selected_models_rates(database, tmp_path):
    first, second = chatgpt_plan_profiles()[:2]
    extra = tomlkit.dumps(
        {
            "oauth_accounts": {"private_plan": {"weekly_credit_limit": 120}},
            "profiles": {"plan": {**first, "oauth_account": "private_plan"}},
        }
    )
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        (added,) = await scene.say("加另一个订阅型号", [f"model add other plan {second['model']}"])
        assert added.get("change"), added
        doc = _saved(scene)
        new = doc["profiles"]["other"]
        assert new["model"] == second["model"]
        assert new["credit_rates"] == second["credit_rates"]
        assert new["oauth_account"] == "private_plan" and not new.get("api_key_env")
        assert doc["oauth_accounts"]["private_plan"]["weekly_credit_limit"] == 120
        (changed,) = await scene.say("用原来的型号", [f"model edit other model {first['model']}"])
        assert changed.get("change"), changed
        assert _saved(scene)["profiles"]["other"]["credit_rates"] == first["credit_rates"]
        assert "private_plan" not in str([added, changed])
        before = scene.profiles.read_bytes()
        (invalid,) = await scene.say("换未定价的型号", ["model edit other model unpriced"])
        assert invalid.get("ok") is False and scene.profiles.read_bytes() == before
        RESULTS["subscription"] = {
            "new_model": second["model"],
            "restored_model": first["model"],
            "correct_rates": True,
            "account_private": True,
        }
