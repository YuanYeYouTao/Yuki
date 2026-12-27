"""Manage API and subscription reasoning through real chat and /ai admin on loopback.

Failure cases, before implementation:
- The implicit target is not the current chat profile, a named edit changes another
  profile with the same underlying model, or edits change routing or disappear on reload.
- An earlier thinking_mode or reasoning_effort_env overrides the owner's edit, the
  resolved environment value leaks into a read or receipt, or ordinary reads omit levels.
- Disabling thinking still sends reasoning, re-enabling loses the selected effort, or
  "none" is confused with omitting the parameter. A subscription silently ignores edits.
- Members can write, an invalid argument or unknown profile writes, or more than one
  change from the same message shares a receipt.

Run: uv run --extra dev pytest -q tests/integration/test_yuki_model_effort_e2e.py
Artifact: test-results/yuki-model-effort-e2e.json
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
from tests.integration.test_chatgpt_plan_e2e import _openai, _signed_in
from tests.support.manage_scene import MEMBER, ManageScene

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "yuki-model-effort-e2e.json"
RESULTS: dict[str, Any] = {}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "suite": "tests/integration/test_yuki_model_effort_e2e.py",
        "suite_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "scenarios": RESULTS,
    }
    ARTIFACT.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _saved(scene: ManageScene) -> dict[str, Any]:
    return tomllib.loads(scene.profiles.read_text(encoding="utf-8"))


async def test_default_and_named_changes_are_distinct_and_survive_reload(database, tmp_path):
    async with ManageScene(database, tmp_path, names=("main", "second")) as scene:
        before = _saved(scene)
        # Keep one API model under two profile names with different defaults.
        await scene.close()
        scene.profiles.write_text(scene.profiles.read_text().replace("second-model", "main-model"))
        await scene.start()
        first, other = await scene.say(
            "主模型调成高，另一个调成低", ["model effort high", "model effort second low"]
        )
        for edit in (first, other):
            assert edit["success"] and edit["change"]["undo"]
        assert first["revision"] != other["revision"]
        saved = _saved(scene)
        assert saved["routes"] == before["routes"]
        assert saved["profiles"]["main"]["reasoning_effort"] == "high"
        assert saved["profiles"]["second"]["reasoning_effort"] == "low"
        receipts = await scene.receipts()
        assert len({r.request_id for r in receipts if r.status == "succeeded"}) == 2
        assert not scene.probes
        await scene.say("你好")
        assert scene.chats[-1]["reasoning_effort"] == "high"
        await scene.admin("model test second")
        assert scene.probes[-1]["reasoning_effort"] == "low"
        await scene.close()
        await scene.start()
        shown, listed = await scene.say("各自的思考程度", ["model show", "model list"], user=MEMBER)
        for result in (shown, listed):
            by_name = {row["profile"]: row for row in result["profiles"]}
            assert by_name["main"]["reasoning_effort"] == "high"
            assert by_name["second"]["reasoning_effort"] == "low"
        RESULTS["two_profiles"] = {
            name: by_name[name]["reasoning_effort"] for name in ("main", "second")
        }


async def test_thinking_and_effort_replace_sources_without_disclosing_values(
    database, tmp_path, monkeypatch
):
    monkeypatch.setenv("TEST_PRIVATE_LEVEL", "xhigh")
    extra = 'reasoning_effort_env = "TEST_PRIVATE_LEVEL"\nthinking_mode = "enabled"\n'
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        public = await scene.say("现在什么模型", ["model show", "model list"], user=MEMBER)
        assert scene.chats[0]["reasoning_effort"] == "xhigh"
        assert "xhigh" not in str(public)
        for result in public:
            row = next(r for r in result["profiles"] if r["profile"] == "main")
            assert row["reasoning_effort"] == "env" and row["thinking_enabled"] is True
        reply = await scene.admin("model effort low")
        assert "xhigh" not in reply
        main = _saved(scene)["profiles"]["main"]
        assert main["reasoning_effort"] == "low" and "reasoning_effort_env" not in main
        await scene.admin("model thinking off")
        main = _saved(scene)["profiles"]["main"]
        assert main["thinking_enabled"] is False and "thinking_mode" not in main
        await scene.admin("model effort minimal")
        efforts = []
        await scene.say("这次不传")
        assert "reasoning_effort" not in scene.chats[-1]
        efforts.append(scene.chats[-1].get("reasoning_effort"))
        await scene.admin("model thinking main on")
        await scene.say("下次使用最新的档位")
        efforts.append(scene.chats[-1]["reasoning_effort"])
        await scene.admin("model effort none")
        await scene.say("显式 none")
        efforts.append(scene.chats[-1]["reasoning_effort"])
        assert efforts == [None, "minimal", "none"]
        RESULTS["api_efforts"] = {"source": "env", "after_changes": efforts}


async def test_plan_uses_the_selected_level_in_streamed_responses(database, tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    async with _openai(monkeypatch) as server:
        await _signed_in(server, tmp_path)
        extra = f"""
[oauth_accounts.main]
[profiles.plan]
provider = "openai"
protocol = "responses"
model = "gpt-6.3-astra"
base_url = "{server.base}/v1"
oauth_account = "main"
timeout_seconds = 5
max_retries = 0
default_temperature = 0.7
default_max_output_tokens = 2048
capabilities = ["tools", "structured_output"]
"""
        async with ManageScene(database, tmp_path, extra=extra) as scene:
            (edited,) = await scene.say("把订阅调到很高", ["model effort plan xhigh"])
            assert edited["success"]
            assert _saved(scene)["profiles"]["plan"]["oauth_account"] == "main"
            assert not server.bodies
            await scene.admin("model test plan")
            request = server.bodies[-1]
            assert request["stream"] and request["reasoning"]["effort"] == "xhigh"
            await scene.admin("model thinking plan off")
            await scene.admin("model test plan")
            assert "reasoning" not in server.bodies[-1]
            RESULTS["subscription"] = {
                "stream": request["stream"],
                "reasoning": [request["reasoning"], server.bodies[-1].get("reasoning")],
            }


async def test_invalid_or_unauthorized_edits_never_save(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        before = scene.profiles.read_bytes()
        denied = await scene.say("改思考", ["model effort low", "model thinking off"], user=MEMBER)
        assert len(denied) == 2 and all(r["error"] == "superuser_required" for r in denied)
        bad = [
            "model effort",
            "model effort unavailable",
            "model effort missing low",
            "model thinking",
            "model thinking maybe",
            "model thinking missing on",
            "model edit main timeout_seconds inf",
            "model edit main thinking_budget_tokens 2048",
        ]
        refused = await scene.say("改一下", bad)
        assert len(refused) == len(bad) and all(not r["ok"] for r in refused)
        assert scene.profiles.read_bytes() == before and not scene.probes
        RESULTS["unchanged"] = {"member": len(denied), "invalid": len(refused)}


async def test_budget_dialect_has_its_own_value_and_undo(database, tmp_path):
    """No made-up effort conversion, no discarded vendor options or silent change of dialect."""
    extra = 'wire_options = { reasoning = "enable_thinking", send_temperature = true }\n'
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        (initial,) = await scene.say("查看预算", ["model list"])
        original = initial["profiles"][0]["thinking_budget_tokens"]
        selected, note = await scene.say(
            "预算 8192", ["model edit main thinking_budget_tokens 8192", "model effort high"]
        )
        assert selected["change"]["to"] == 8192
        assert "不发送档位" in note["change"]["effective"]
        await scene.say("确认请求")
        assert scene.chats[-1]["thinking_budget"] == 8192
        assert "reasoning_effort" not in scene.chats[-1]
        assert _saved(scene)["profiles"]["main"]["wire_options"]["send_temperature"]
        changed = await scene.admin("model edit main thinking_budget_tokens 2048")
        assert "2048" in changed
        await scene.admin("undo")
        await scene.say("再次确认")
        assert scene.chats[-1]["thinking_budget"] == 8192
        RESULTS["budget"] = {"before": original, "after_undo": 8192}
