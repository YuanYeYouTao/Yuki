"""E2E: configuration writes never leave a deployment that cannot start or loses a section.

Chat admin commands run through the real container, command service and SQLite writer;
a restart is ``ApplicationContainer.create`` on the same database; ``yuki setup`` runs the
real wizard (``_configure``) in a temporary deployment directory. Facts go to
``test-results/config-integrity-e2e.json`` without timings, paths or IDs, so two runs of
one commit give the same bytes.

Failure cases written before the change:

#777 restart-required overrides
R1  ``config set vision.enabled true`` without a complete vision connection is saved as
    "restart required", so the next startup fails;
R2  ``config unset vision.base_url`` while vision.enabled=true is saved removes what the
    next startup needs;
R3  ``config rollback`` of the change that created vision.base_url does the same;
R4  a live concurrency update is refused, or is not active now and after restart;
R5  an override already stored (the environment changed after the save) fails startup
    with a message that does not name that override, names overrides valid on their own,
    or echoes a configured value;
R6  the check inside the SQLite writer rereads the SOUL file (file I/O in the writer): a
    temporarily missing SOUL file fails an unrelated override write.
R7  removing an activated startup override is not shown as pending.

#780 one constraint declaration
C1  admin refuses a value the environment accepts (reply.hard_max_messages 25);
C2  admin accepts a value the environment refuses (memory.lexical_candidate_limit 0, a
    bound declared only on the domain model);
C3  for some numeric key and probe value, admin and environment disagree.

#778 setup rewrite of model_profiles.toml
S1  re-running setup for the web section drops the semantic_observation route saved by
    ``admin model semantic use`` or the server-side profile headers;
S2  a model save landing between the wizard's read and its confirmation is overwritten
    (no CAS), or the refused attempt still writes .env.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import time
import tomllib
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import tomlkit
from pydantic import ValidationError
from sqlalchemy import select
from tests.integration.test_database_lifecycle_ownership import app_settings
from tests.support.canonical_identity import ensure_presence, ensure_space
from tests.unit.test_group_route_recovery import Bot, message

from yuki.admin.config_files import ConfigFileService
from yuki.admin.models import ConfigApplyMode
from yuki.config import Settings
from yuki.container import ApplicationContainer
from yuki.conversation.hydrate import ensure_canonical_conversation
from yuki.deployment_setup.command import _configure, _load_current_configuration
from yuki.deployment_setup.service import SetupPaths, validate_configuration
from yuki.deployment_setup.terminal import TerminalUI
from yuki.domain.profiles import UserProfileSnapshot
from yuki.model_runtime.semantic_observation import semantic_use_document
from yuki.persistence.models import AdminOperationEventModel, RuntimeConfigOverrideModel
from yuki.services.policies import CommandName

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "config-integrity-e2e.json"
EXPECTED = ("C1", "C2", "C3", "R1", "R2", "R3", "R4", "R5", "R6", "R7", "S1", "S2")
RESULTS: dict[str, Any] = {}
VISION_URL = "https://vision.invalid/v1"
VALIDATION_ERROR = "操作未完成：validation_error"


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    scenarios = json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_config_integrity_e2e.py",
                "suite_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "scenarios": RESULTS,
                "scenarios_passed": sorted(RESULTS),
                "all_scenarios_passed": sorted(RESULTS) == sorted(EXPECTED),
                "results_sha256": hashlib.sha256(scenarios.encode()).hexdigest(),
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _settings(database, tmp_path: Path, **overrides: Any) -> Settings:
    settings = app_settings(database, tmp_path)
    return Settings(_env_file=None, **{**settings.model_dump(), **overrides})


async def _start(
    database, settings: Settings, *, paired: bool = False
) -> tuple[ApplicationContainer, Bot]:
    app = await ApplicationContainer.create(settings)
    async with database.immediate_session() as session:
        presence = await ensure_presence(session, "8000")
        space = await ensure_space(session, "2001")
        if not paired:
            await ensure_canonical_conversation(
                session, kind="space", primary_scope_key="bot:8000:group:2001", space_id=space
            )
    bot = Bot("8000")
    app.gateway_registry.connect(bot, provider_id="snowluma", presence_id=presence)
    await app.route_monitor.on_connection_change()
    return app, bot


async def _admin(app: ApplicationContainer, bot: Bot, argument: str) -> str:
    request = message("/ai admin " + argument, message_id=f"config-{uuid4()}")
    admitted = await app.canonical_ingress.pre_admit(bot, request)
    appended = await app.canonical_uow.append_inbound(admitted.message, admitted)
    request = replace(admitted.message, source_event_id=appended.event.id)
    profile = UserProfileSnapshot(
        request.sender.user_id, request.scope_type, group_id=request.group_id
    )
    reply = await app.command_service.execute(
        CommandName.ADMIN, request, request.scope(), profile, argument, time.perf_counter()
    )
    return reply.text


async def _stored(database) -> dict[str, Any]:
    async with database.read_session() as session:
        rows = await session.scalars(select(RuntimeConfigOverrideModel))
        return {row.config_key: json.loads(row.value_json) for row in rows}


def _outcome(reply: str) -> str:
    if reply.startswith("操作未完成："):
        return "refused"
    if "需要重启 Bot 后生效" in reply:
        return "saved_pending_restart"
    return "saved" if "已处理" in reply else reply


async def test_restart_overrides_keep_the_next_startup_valid(database, tmp_path):
    with_key = _settings(database, tmp_path, vision_api_key="fixture-vision-key")
    app, bot = await _start(database, with_key)
    try:
        r1 = await _admin(app, bot, "config set vision.enabled true")
        r1_stored = sorted(await _stored(database))
        assert r1.startswith(VALIDATION_ERROR) and "VISION_BASE_URL" in r1
        assert r1_stored == []

        assert _outcome(await _admin(app, bot, f"config set vision.base_url {VISION_URL}")) == (
            "saved_pending_restart"
        )
        # A pending URL cannot be used by the current process.
        assert _outcome(await _admin(app, bot, "config set vision.enabled true")) == "refused"
        await app.close()
        await app.database.close()
        app, bot = await _start(database, with_key, paired=True)
        assert _outcome(await _admin(app, bot, "config set vision.enabled true")) == "saved"
        assert app.settings.vision_enabled
        r2 = await _admin(app, bot, "config unset vision.base_url")
        assert r2.startswith(VALIDATION_ERROR) and "VISION_BASE_URL" in r2
        assert (await _stored(database))["vision.base_url"] == VISION_URL
        async with database.read_session() as session:
            base_url_change = await session.scalar(
                select(AdminOperationEventModel.id).where(
                    AdminOperationEventModel.target_id == "vision.base_url",
                    AdminOperationEventModel.operation == "set_override",
                    AdminOperationEventModel.success.is_(True),
                )
            )
        r3 = await _admin(app, bot, f"config rollback {base_url_change}")
        assert r3.startswith(VALIDATION_ERROR) and "VISION_BASE_URL" in r3
        r4 = await _admin(app, bot, "config set global.llm_concurrency 8")
        assert _outcome(r4) == "saved"
        assert app.settings.global_llm_concurrency == 8
        stored = await _stored(database)
        assert stored == {
            "vision.base_url": VISION_URL,
            "vision.enabled": True,
            "global.llm_concurrency": 8,
        }
    finally:
        await app.close()
        await app.database.close()
    RESULTS["R1"] = {"reply": _outcome(r1), "stored": r1_stored}
    RESULTS["R2"] = {"reply": _outcome(r2), "vision.base_url_kept": True}
    RESULTS["R3"] = {"reply": _outcome(r3), "vision.base_url_kept": True}

    restarted = await ApplicationContainer.create(with_key)
    try:
        active = restarted.settings
        assert (active.global_llm_concurrency, active.vision_enabled) == (8, True)
        assert active.vision_base_url == VISION_URL
    finally:
        await restarted.close()
        await restarted.database.close()
    RESULTS["R4"] = {"reply": _outcome(r4), "active_after_restart": {"global_llm_concurrency": 8}}

    without_key = _settings(database, tmp_path)
    with pytest.raises(ValueError) as failure:
        await ApplicationContainer.create(without_key)
    text = str(failure.value)
    named = sorted(key for key in stored if key in text)
    assert named == ["vision.enabled"], text
    assert VISION_URL not in text and "fixture-vision-key" not in text
    RESULTS["R5"] = {"named": named, "echoes_values": False}


async def test_restart_override_check_does_not_reread_the_soul_file(database, tmp_path):
    soul = tmp_path / "SOUL.md"
    shutil.copyfile(ROOT / "config/SOUL.md", soul)
    app, bot = await _start(database, _settings(database, tmp_path, soul_file=soul))
    try:
        soul.rename(tmp_path / "SOUL.md.editing")
        reply = await _admin(app, bot, "config set global.llm_concurrency 6")
    finally:
        await app.close()
        await app.database.close()
    assert _outcome(reply) == "saved"
    assert (await _stored(database))["global.llm_concurrency"] == 6
    RESULTS["R6"] = {"reply": _outcome(reply)}


async def test_admin_accepts_exactly_what_the_environment_accepts(database, tmp_path):
    settings = _settings(database, tmp_path)
    app, bot = await _start(database, settings)
    try:
        c1 = await _admin(app, bot, "config set reply.hard_max_messages 25")
        c2 = await _admin(app, bot, "config set memory.lexical_candidate_limit 0")
        assert _outcome(c1) == "saved"
        assert _outcome(c2) == "refused" and "memory.lexical_candidate_limit" in c2
        assert await _stored(database) == {"reply.hard_max_messages": 25}
        RESULTS["C1"] = {"reply.hard_max_messages=25": _outcome(c1)}
        RESULTS["C2"] = {"memory.lexical_candidate_limit=0": _outcome(c2)}

        runtime = app.runtime_config
        probes: dict[str, tuple[object, ...]] = {
            "integer": (-1, 0, 1, 8, 21, 101, 5001, 10**9),
            "number": (-0.5, 0.0, 0.005, 0.5, 1.0, 1.5, 61.0, 1e6),
        }
        disagreements: list[str] = []
        checked = 0
        for spec in runtime.registry.list():
            if spec.value_type not in probes or not spec.mutable:
                continue
            for value in probes[spec.value_type]:
                try:
                    Settings(
                        _env_file=None,
                        **{
                            **settings.model_dump(),
                            **dict.fromkeys(spec.settings_fields, value),
                        },
                    )
                    environment = True
                except ValidationError:
                    environment = False
                result = await runtime.set_override(
                    spec.key,
                    value,
                    scope_type="global",
                    scope_id="",
                    actor_user_id="9000",
                    trigger_message_id=f"probe-{uuid4()}",
                )
                if result.success:
                    await runtime.delete_override(
                        spec.key,
                        scope_type="global",
                        scope_id="",
                        actor_user_id="9000",
                        trigger_message_id=f"probe-{uuid4()}",
                    )
                checked += 1
                if result.success != environment:
                    disagreements.append(f"{spec.key}={value} admin={result.success}")
    finally:
        await app.close()
        await app.database.close()
    assert disagreements == []
    assert checked > 500
    RESULTS["C3"] = {"disagreements": disagreements, "probes_checked": checked}
    assert any(
        spec.apply_mode is ConfigApplyMode.RESTART_REQUIRED for spec in runtime.registry.list()
    )


@pytest.fixture(autouse=True)
def _setup_asks_no_vendor(no_vendor_is_asked: None) -> None: ...


def _deployment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SetupPaths:
    root = tmp_path / "deployment"
    (root / "config").mkdir(parents=True)
    (root / "config/SOUL.md").write_text("Test persona", encoding="utf-8")
    paths = SetupPaths(root)
    paths.env_example.write_text((ROOT / ".env.example").read_text("utf-8"), encoding="utf-8")
    monkeypatch.chdir(root)
    first = iter(
        (
            "12345",
            "deepseek/responses",
            "https://api.deepseek.com/v1",
            "deepseek-main",
            "n",
            "n",
            "native",
            "n",
            "n",
            "n",
            "n",  # bundled SnowLuma
            "n",  # Telegram
            "skip",  # Feishu or Lark
            "n",  # QQ official Bot
            "y",
        )
    )
    ui = TerminalUI(
        no_color=True,
        input_fn=lambda _prompt: next(first),
        secret_fn=lambda _prompt: "test-api-key",
        output=StringIO(),
    )
    assert _configure(paths, ui) == 0
    return paths


async def _semantic_use(paths: SetupPaths, request_model: str) -> dict[str, Any]:
    """What ``yuki admin model semantic use`` saves through the admin model writer."""
    configuration, _document = _load_current_configuration(paths)
    service = ConfigFileService(validate_configuration(paths, configuration))
    snapshot = await service.read()
    document, _key = semantic_use_document(
        snapshot["document"], provider="jev", request_model=request_model
    )
    await service.save(snapshot["revision"], {"document": document})
    return tomllib.loads(paths.model_profiles.read_text("utf-8"))["semantic_observation"]


def _rerun_web(paths: SetupPaths, on_confirm) -> tuple[int, str]:
    output = StringIO()
    confirmations = iter(range(1, 10))

    def answer(prompt: str) -> str:
        if "逗号分隔" in prompt:
            return "web"
        if prompt.startswith("请选择"):
            return "native"
        if "确认写入以上配置" in prompt:
            on_confirm(next(confirmations))
            return "y"
        raise AssertionError(prompt)

    ui = TerminalUI(no_color=True, input_fn=answer, output=output)
    return _configure(paths, ui), output.getvalue()


def test_setup_rewrite_keeps_semantic_route_and_concurrent_saves(tmp_path, monkeypatch):
    paths = _deployment(tmp_path, monkeypatch)
    saved = asyncio.run(_semantic_use(paths, "jev-1.13.0"))
    with_headers = tomlkit.parse(paths.model_profiles.read_text("utf-8"))
    with_headers["profiles"]["primary_agent"]["headers"] = {"X-Fixture": "kept"}  # type: ignore[index]
    paths.model_profiles.write_text(tomlkit.dumps(with_headers), encoding="utf-8")

    code, _ = _rerun_web(paths, lambda _attempt: None)
    after = tomllib.loads(paths.model_profiles.read_text("utf-8"))
    assert code == 0
    assert after["semantic_observation"] == saved
    assert after["profiles"]["primary_agent"]["headers"] == {"X-Fixture": "kept"}
    assert after["search_backend"] == "model"
    RESULTS["S1"] = {
        "semantic_route_kept": after["semantic_observation"]["route"],
        "headers_kept": True,
    }

    environment = paths.env.read_bytes()
    concurrent: dict[str, Any] = {}

    def concurrent_save(attempt: int) -> None:
        if attempt == 1:
            concurrent["section"] = asyncio.run(_semantic_use(paths, "jev-1.14.0"))
        else:
            concurrent["env_after_refused_attempt"] = paths.env.read_bytes() == environment

    code, output = _rerun_web(paths, concurrent_save)
    final = tomllib.loads(paths.model_profiles.read_text("utf-8"))
    assert code == 0
    assert "模型配置已被其他入口修改" in output
    assert concurrent["env_after_refused_attempt"] is True
    assert final["semantic_observation"] == concurrent["section"]
    RESULTS["S2"] = {
        "refused_attempt_wrote_env": False,
        "concurrent_request_model_kept": final["semantic_observation"]["connections"]["jev"][
            "request_model"
        ],
    }


async def test_unset_activated_restart_field_reports_environment(database, tmp_path):
    """Removing an activated startup override must stay pending until the next startup."""
    base = _settings(database, tmp_path, plugin_system_enabled=False)
    app, bot = await _start(database, base)
    try:
        await _admin(app, bot, "config set plugins.enabled true")
    finally:
        await app.close()
        await app.database.close()
    app, bot = await _start(database, base, paired=True)
    try:
        assert app.settings.plugin_system_enabled
        result = await _admin(app, bot, "config unset plugins.enabled")
        assert await app.runtime_config.pending_restart_entries() == ("plugins.enabled",)
        assert "重启" in result and app.settings.plugin_system_enabled
        assert not await _stored(database)
    finally:
        await app.close()
        await app.database.close()
    app = await ApplicationContainer.create(base)
    try:
        assert not app.settings.plugin_system_enabled
        assert not await app.runtime_config.pending_restart_entries()
        RESULTS["R7"] = {"pending": True, "reverted": True}
    finally:
        await app.close()
        await app.database.close()
