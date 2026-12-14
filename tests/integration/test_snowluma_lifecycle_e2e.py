"""Isolated E2E & fault-recovery verification for SnowLuma lifecycle management (F1-F5).

Covers:
- F1: Linux PR_SET_CHILD_SUBREAPER QQ relaunch adoption (setsid double-relaunch, no dual process,
      no supervisor FATAL, helper/socket cleanup on crash, <10s SIGTERM full subtree teardown,
      stale SingletonLock & orphan cleanup, multi-account HOME isolation) inside an isolated
      ephemeral Docker container using yuki:arm64-snowluma-2.1.1 with a synthetic fake QQ.
- F2: Read-only snowluma-runtime volume security (unprivileged snowluma cannot tamper), container
      healthcheck.py (pass pre-login, fail on stopped program or duplicate QQ), Bot-side
      OneBotConnectionMonitor heartbeat/online/good/bot_status projection, stale-socket probe
      and exact-handle eviction, /healthz & /admin/v1/health & /admin/v1/platforms truth.
- F3: Independent start/stop/restart/disable/status/logs in deploy/snowluma.sh & yuki setup
      snowluma --disable (preserving QQ data, secrets, and other profiles).
- F4: Compose mem_limit (default 4g & 0 unlimited), snowluma-runtime volume across both compose
      files, /onebot/v11/snowluma/lifecycle-state Bearer auth, and in-container watchdog defer
      on active VNC / display_active / in_flight / quiet window + ordered safe restart + cooldown.
- F5: render-snowluma-config reconnectIntervalMs=5000, disconnect reconnect catchup via
      get_group_msg_history / get_friend_msg_history, durable deduplication across live/catchup
      concurrency & differing sub_type / ephemeral URLs, /ai forgetme non-replay, privacy-erased
      receipt safety, /ai new generation boundary, paused/disabled group filtering, error isolation.

Reconnect failures with historical QQ identifiers:
- A group name, whitespace or lookalike numeric address gets sent to OneBot as a real group.
- An invalid but recent private account crowds a reachable peer out of the history limit.
- Unaddressable records hold the disconnect window open after a genuine API failure clears.

Zero real QQ accounts, zero live services, zero external messages.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import nonebot
import pytest
from fastapi import FastAPI
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message, PrivateMessageEvent
from nonebot.config import Config, Env
from nonebot.drivers import Request, WebSocket
from nonebot.drivers.fastapi import Driver
from nonebot.exception import WebSocketClosed
from sqlalchemy import func, select
from tests.conftest import make_settings
from tests.integration.test_participation_latency_health_runtime import (
    HEALTH_TOKEN,
    build_real_container,
)
from tests.unit.test_admin_operator_access import operator_file
from tests.unit.test_group_route_recovery import (
    ensure_canonical_conversation,
    ensure_person,
    ensure_presence,
    ensure_space,
)
from tests.unit.test_http_environment import compose_command as compose_fixture

import yuki.main as main
from yuki.adapters.onebot.catchup import OneBotReconnectCatchup
from yuki.adapters.onebot.lifecycle import (
    OneBotConnectionMonitor,
    attach_snowluma_lifecycle_route,
    configure_process_onebot_monitor,
)
from yuki.adapters.onebot.normalizer import normalize_event
from yuki.adapters.onebot.provider_adapter import (
    PROVIDER_CONFLICT_CATEGORY,
    SnowLumaOneBotAdapter,
)
from yuki.adapters.onebot.sender import OneBotSender
from yuki.admin.authority.operators import ControlOperatorAccess
from yuki.admin_api.http import attach_admin_api
from yuki.cli import _render_snowluma_config
from yuki.conversation.canonical_db_models import (
    CanonicalConversationModel,
    CanonicalEventReceiptModel,
    SpaceBindingIngestRouteModel,
)
from yuki.deployment_setup.service import (
    EnvironmentDocument,
    SetupPaths,
    SetupValidationError,
    _validate_snowluma_lifecycle_configuration,
    disable_snowluma,
    enable_snowluma,
)
from yuki.deployment_setup.snowluma_runtime import materialize_snowluma_runtime
from yuki.domain.conversations import ScopeType
from yuki.domain.messages import InboundMessage, OutboundMessage, SenderIdentity
from yuki.gateway.registry import configure_process_registry
from yuki.identity.db_models import (
    IdentityBindingModel,
    SpaceBindingModel,
)
from yuki.identity.errors import CanonicalIdentityError
from yuki.persistence.models import ChatEventModel
from yuki.services.processor import ProcessResult

ROOT = Path(__file__).resolve().parents[2]
compose_command = compose_fixture
TOKEN = "snowluma-lifecycle-e2e-token-0123456789"
ARTIFACT_DIR = Path(
    os.environ.get(
        "YUKI_SNOWLUMA_E2E_ARTIFACT_DIR",
        str(ROOT / ".pytest_cache" / "snowluma-lifecycle-evidence"),
    )
)


def _write_artifact(name: str, payload: dict[str, object]) -> Path:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    path = ARTIFACT_DIR / name
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


class _TestSocket(WebSocket):
    def __init__(self, self_id: str, token: str | None) -> None:
        headers = {"X-Self-ID": self_id}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        super().__init__(request=Request("GET", "ws://bot/onebot/v11/snowluma/ws", headers=headers))
        self.accepted = asyncio.Event()
        self.hang_up = asyncio.Event()
        self.closed_with: tuple[int, str] | None = None

    @property
    def closed(self) -> bool:
        return self.closed_with is not None

    async def accept(self) -> None:
        self.accepted.set()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_with = self.closed_with or (code, reason)
        self.hang_up.set()

    async def receive(self) -> str:
        await self.hang_up.wait()
        raise WebSocketClosed(1000)

    receive_text = receive_bytes = receive

    async def send_text(self, data: str) -> None:
        del data

    send_bytes = send_text


def _docker_image_present(image: str) -> bool:
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode == 0


async def test_onebot_health_lifecycle_state_and_stale_reaper_e2e(
    database, tmp_path, monkeypatch
) -> None:
    """F2 & F4.4: real ASGI + SQLite + OneBot monitor health projection & stale-socket eviction."""
    monkeypatch.setenv("COMPOSE_PROFILES", "snowluma")
    monkeypatch.setenv("SNOWLUMA_VNC_HOST", "snowluma")
    app, _, _ = await build_real_container(database, tmp_path, monkeypatch, False)
    evidence: dict[str, object] = {}
    try:
        ops_dir = tmp_path / "ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        policy_path, _ = operator_file(
            ops_dir,
            capabilities=("control.health.read", "control.config.file.content.read"),
        )
        admin_api = replace(app.admin_api, access=ControlOperatorAccess(database, policy_path))
        await app.onebot_monitor.close()
        monitor = OneBotConnectionMonitor(
            app.gateway_registry,
            onebot_access_token=TOKEN,
            stale_min_seconds=0.1,
            stale_multiplier=1.0,
            probe_timeout_seconds=0.2,
        )
        app.onebot_monitor = monitor
        app.gateway_health_sources["qq"] = monitor.health
        configure_process_registry(app.gateway_registry)
        configure_process_onebot_monitor(monitor)

        monkeypatch.setattr(Driver, "_adapters", {})
        monkeypatch.setattr(Driver, "_bot_connection_hook", set())
        monkeypatch.setattr(Driver, "_bot_disconnection_hook", set())
        driver = Driver(Env(_env_file=None), Config(_env_file=None, onebot_access_token=TOKEN))
        monkeypatch.setattr(nonebot, "_driver", driver)
        driver.register_adapter(SnowLumaOneBotAdapter)
        adapter = driver._adapters[SnowLumaOneBotAdapter.get_name()]

        http_app = FastAPI()
        monkeypatch.setattr(main, "get_container", lambda: app)
        main.register_health_routes(http_app)
        attach_admin_api(http_app, lambda: admin_api)
        attach_snowluma_lifecycle_route(http_app, lambda: monitor, lambda: TOKEN)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app, raise_app_exceptions=False),
            base_url="http://snowluma-health-e2e",
        ) as client:
            # F2.2 & H1: newly enabled SnowLuma before first QR login stays /healthz status=ok
            pre_login_healthz = (await client.get("/healthz")).json()
            assert pre_login_healthz["status"] == "ok"
            assert pre_login_healthz["onebot_connected"] is False
            assert pre_login_healthz["gateways"]["qq"] == {
                "enabled": True,
                "running": False,
                "healthy": None,
            }
            pre_login_platforms = (
                await client.get(
                    "/admin/v1/platforms", headers={"Authorization": f"Bearer {HEALTH_TOKEN}"}
                )
            ).json()["data"]["platforms"]["qq"]
            assert pre_login_platforms["login_available"] is True
            assert pre_login_platforms["health"]["enabled"] is True
            assert pre_login_platforms["health"]["healthy"] is None
            evidence["pre_login"] = {
                "healthz_status": pre_login_healthz["status"],
                "qq": pre_login_healthz["gateways"]["qq"],
            }

            # F4.4: lifecycle-state rejects missing/wrong token and allows valid Bearer token
            assert (await client.get("/onebot/v11/snowluma/lifecycle-state")).status_code == 401
            assert (
                await client.get(
                    "/onebot/v11/snowluma/lifecycle-state",
                    headers={"Authorization": "Bearer wrong-token"},
                )
            ).status_code == 401
            with monitor.track_display(), monitor.track_in_flight():
                active_ls = (
                    await client.get(
                        "/onebot/v11/snowluma/lifecycle-state",
                        headers={"Authorization": f"Bearer {TOKEN}"},
                    )
                ).json()
            assert active_ls["display_active"] is True
            assert active_ls["in_flight_count"] == 1
            idle_ls = (
                await client.get(
                    "/onebot/v11/snowluma/lifecycle-state",
                    headers={"Authorization": f"Bearer {TOKEN}"},
                )
            ).json()
            assert idle_ls["display_active"] is False
            assert idle_ls["in_flight_count"] == 0
            evidence["lifecycle_state_auth"] = {"active": active_ls, "idle": idle_ls}

            # F2.3-F2.6: connect real adapter socket, test conflict, heartbeat, offline,
            # receive stalled, stale probe + exact socket eviction, and clean reconnect.
            sock1 = _TestSocket("8000", TOKEN)
            serving1 = asyncio.create_task(adapter._handle_ws(sock1))
            await asyncio.wait_for(sock1.accepted.wait(), 5)
            bot1 = adapter.bots["8000"]

            # F2.6: duplicate live connection is rejected with provider_conflict
            dup = _TestSocket("8000", TOKEN)
            await asyncio.wait_for(adapter._handle_ws(dup), 5)
            assert dup.closed_with == (1008, PROVIDER_CONFLICT_CATEGORY)

            # Healthy heartbeat
            monitor.record_heartbeat(bot1, status={"online": True, "good": True}, interval_ms=500)
            healthy_hz = (await client.get("/healthz")).json()
            assert healthy_hz["onebot_connected"] is True
            assert healthy_hz["gateways"]["qq"] == {
                "enabled": True,
                "running": True,
                "healthy": True,
            }

            # F2.4: receive stalled (good=False)
            monitor.record_heartbeat(bot1, status={"online": True, "good": False}, interval_ms=500)
            stalled_hz = (await client.get("/healthz")).json()
            stalled_plat = (
                await client.get(
                    "/admin/v1/platforms", headers={"Authorization": f"Bearer {HEALTH_TOKEN}"}
                )
            ).json()["data"]["platforms"]["qq"]["health"]
            assert stalled_hz["onebot_connected"] is False
            assert stalled_hz["gateways"]["qq"]["healthy"] is False
            assert stalled_plat["last_error_category"] == "snowluma_receive_stalled"

            # F2.3 & M1: QQ offline -> online recovery clears qq_offline without sticky good=False
            monitor.record_bot_status(bot1, online=False)
            offline_plat = (
                await client.get(
                    "/admin/v1/platforms", headers={"Authorization": f"Bearer {HEALTH_TOKEN}"}
                )
            ).json()["data"]["platforms"]["qq"]["health"]
            assert offline_plat["healthy"] is False
            assert offline_plat["last_error_category"] == "qq_offline"

            monitor.record_heartbeat(bot1, status={"online": True, "good": True}, interval_ms=500)
            monitor.record_bot_status(bot1, online=False)
            monitor.record_bot_status(bot1, online=True)
            recovered_plat = (
                await client.get(
                    "/admin/v1/platforms", headers={"Authorization": f"Bearer {HEALTH_TOKEN}"}
                )
            ).json()["data"]["platforms"]["qq"]["health"]
            assert recovered_plat["healthy"] is True
            assert recovered_plat["last_error_category"] is None

            # F2.5: heartbeat timeout + failing get_status evicts stale socket & allows reconnect
            bot1.call_api = AsyncMock(side_effect=TimeoutError("half_open"))  # type: ignore[method-assign]
            await asyncio.sleep(0.55)
            closed = await monitor.probe_stale_connections()
            assert closed == 1
            await asyncio.wait_for(serving1, 5)
            assert sock1.closed_with == (1001, "heartbeat_timeout")

            # After eviction, SnowLuma reconnects cleanly without provider_conflict
            sock2 = _TestSocket("8000", TOKEN)
            serving2 = asyncio.create_task(adapter._handle_ws(sock2))
            await asyncio.wait_for(sock2.accepted.wait(), 5)
            reconnected_hz = (await client.get("/healthz")).json()
            assert reconnected_hz["onebot_connected"] is True
            sock2.hang_up.set()
            await asyncio.wait_for(serving2, 5)

            # After disconnect, reports disconnected
            disc_plat = (
                await client.get(
                    "/admin/v1/platforms", headers={"Authorization": f"Bearer {HEALTH_TOKEN}"}
                )
            ).json()["data"]["platforms"]["qq"]["health"]
            assert disc_plat["healthy"] is False
            assert disc_plat["last_error_category"] == "disconnected"
            # M2: external standalone OneBot (no bundled snowluma profile) preserves DB Presence
            # visibility on cold start before any connection arrives.
            monkeypatch.setenv("COMPOSE_PROFILES", "")
            monkeypatch.setenv("SNOWLUMA_VNC_HOST", "")
            standalone_monitor = OneBotConnectionMonitor(
                app.gateway_registry, onebot_access_token=TOKEN
            )
            assert await standalone_monitor.health() is None
            async with database.immediate_session() as session:
                await ensure_presence(session, "8000")
            app.gateway_health_sources["qq"] = standalone_monitor.health
            standalone_hz = (await client.get("/healthz")).json()
            assert standalone_hz["gateways"]["qq"] == {
                "enabled": True,
                "running": False,
                "healthy": False,
            }

            evidence["transitions"] = {
                "stalled": stalled_plat["last_error_category"],
                "offline": offline_plat["last_error_category"],
                "recovered_after_online": recovered_plat["healthy"],
                "stale_evicted_sockets": closed,
                "reconnected": reconnected_hz["onebot_connected"],
                "disconnected": disc_plat["last_error_category"],
                "standalone_cold_start": standalone_hz["gateways"]["qq"],
            }
        _write_artifact("onebot-health-e2e.json", evidence)
    finally:
        configure_process_onebot_monitor(None)
        configure_process_registry(None)
        await app.close()


async def test_onebot_reconnect_catchup_dedup_privacy_and_boundaries_e2e(
    database, tmp_path
) -> None:
    """F5 & C2: disconnect catchup replays missed messages only, zero dupes, no forgetme replay."""
    from tests.support.model_profiles import write_fake_profiles

    from yuki.container import ApplicationContainer

    profiles = write_fake_profiles(tmp_path / "models.toml")
    app = ApplicationContainer(
        make_settings(
            database.url,
            plugin_system_enabled=False,
            model_profiles_file=profiles,
            onebot_access_token=TOKEN,
            onebot_reconnect_catchup_max_age_seconds=3600,
        ),
        database=database,
    )
    now = datetime.now(UTC)
    disconnect_time = now - timedelta(seconds=60)

    class _FakeBot:
        def __init__(self, self_id: str, history: dict[tuple[str, int], Any]) -> None:
            self.self_id = self_id
            self._history = history
            self.sent: list[dict[str, Any]] = []

        async def call_api(self, action: str, **params: Any) -> Any:
            if action == "get_group_msg_history":
                key = ("group", int(params["group_id"]))
                value = self._history.get(key, [])
                if isinstance(value, Exception):
                    raise value
                return {"messages": value}
            if action == "get_friend_msg_history":
                key = ("private", int(params["user_id"]))
                value = self._history.get(key, [])
                if isinstance(value, Exception):
                    raise value
                return {"messages": value}
            raise AssertionError(f"unexpected call_api: {action}")

        async def send(self, event: Any, message: Any) -> dict[str, int]:
            self.sent.append({"event_id": getattr(event, "message_id", None), "msg": str(message)})
            return {"message_id": 99000 + len(self.sent)}

    try:
        seed_time = now - timedelta(hours=1)
        async with database.immediate_session() as session:
            presence_id = await ensure_presence(session, "8000", now=seed_time)
            person_active = await ensure_person(session, "9001", now=seed_time)
            person_forgotten = await ensure_person(session, "9002", now=seed_time)
            space_enabled = await ensure_space(session, "2001", now=seed_time)
            space_paused = await ensure_space(session, "2002", now=seed_time)
            space_failing = await ensure_space(session, "2003", now=seed_time)

            binding_2001 = await session.scalar(
                select(SpaceBindingModel).where(SpaceBindingModel.space_id == space_enabled)
            )
            binding_2002 = await session.scalar(
                select(SpaceBindingModel).where(SpaceBindingModel.space_id == space_paused)
            )
            binding_2003 = await session.scalar(
                select(SpaceBindingModel).where(SpaceBindingModel.space_id == space_failing)
            )
            assert binding_2001 and binding_2002 and binding_2003
            bindings = [binding_2001, binding_2002, binding_2003]
            for label in ("old group", "2 004", "2_005", "+2006", "02007", "２００８", "0"):
                historical = await ensure_space(session, label, now=seed_time)
                binding = await session.scalar(
                    select(SpaceBindingModel).where(SpaceBindingModel.space_id == historical)
                )
                assert binding is not None
                bindings.append(binding)
            for binding in bindings:
                session.add(
                    SpaceBindingIngestRouteModel(
                        space_binding_id=binding.id,
                        ingest_presence_id=presence_id,
                        paused=(binding.id == binding_2002.id),
                        route_generation=1,
                        revision=1,
                        created_at=now,
                        updated_at=now,
                    )
                )
            await session.flush()

            conv_group_2001 = (
                await ensure_canonical_conversation(
                    session,
                    kind="space",
                    primary_scope_key="bot:8000:group:2001",
                    space_id=space_enabled,
                    space_binding_id=binding_2001.id,
                )
            ).conversation_id
            binding_p1 = await session.scalar(
                select(IdentityBindingModel).where(IdentityBindingModel.person_id == person_active)
            )
            assert binding_p1 is not None
            conv_private = (
                await ensure_canonical_conversation(
                    session,
                    kind="private",
                    primary_scope_key="bot:8000:private:9001",
                    person_id=person_active,
                    identity_binding_id=binding_p1.id,
                    presence_id=presence_id,
                )
            ).conversation_id
            # Add a generation boundary event (/ai new) at T - 20s in group 2001
            gen_anchor = ChatEventModel(
                bot_user_id="8000",
                origin_key="100",
                native_message_id="100",
                scope_type="group",
                group_id="2001",
                private_peer_user_id=None,
                sender_user_id="9001",
                direction="inbound",
                event_kind="message",
                content="/ai new",
                segments_json="[]",
                occurred_at=now - timedelta(seconds=20),
                observed_at=now - timedelta(seconds=20),
                canonical_event_id=str(uuid4()),
                canonical_conversation_id=conv_group_2001,
                author_kind="person",
                author_person_id=person_active,
                ingress_presence_id=presence_id,
                suppression_status="keeper",
            )
            session.add(gen_anchor)
            await session.flush()
            conv_row = await session.get(CanonicalConversationModel, conv_group_2001)
            assert conv_row is not None
            conv_row.last_event_id = gen_anchor.id
            conv_row.last_generation_change_event_id = gen_anchor.id
            conv_row.starts_after_event_id = gen_anchor.id
            # Seed a prior private event so conv_private is known
            session.add(
                ChatEventModel(
                    bot_user_id="8000",
                    origin_key="200",
                    native_message_id="200",
                    scope_type="private",
                    group_id=None,
                    private_peer_user_id="9001",
                    sender_user_id="9001",
                    direction="inbound",
                    event_kind="message",
                    content="before disconnect",
                    segments_json="[]",
                    occurred_at=now - timedelta(minutes=10),
                    observed_at=now - timedelta(minutes=10),
                    canonical_event_id=str(uuid4()),
                    canonical_conversation_id=conv_private,
                    author_kind="person",
                    author_person_id=person_active,
                    ingress_presence_id=presence_id,
                    suppression_status="keeper",
                )
            )

        # Record one live message BEFORE catchup (and erase another via forget_person_by_id!)
        pre_bot = _FakeBot("8000", {})
        app.gateway_registry.connect(pre_bot, provider_id="snowluma", presence_id=presence_id)
        app.onebot_monitor.on_connect(pre_bot)

        # Stored opaque IDs are valid ledger provenance. The newer unaddressable
        # peer must not take the only private history slot from 9001.
        legacy = InboundMessage(
            ingress_key="201",
            native_message_id="201",
            event_type="message:private:friend",
            scope_type=ScopeType.PRIVATE,
            sender=SenderIdentity(user_id="9_003"),
            text="historical fixture",
            bot_user_id="8000",
        )
        admitted = await app.canonical_ingress.pre_admit(pre_bot, legacy)
        assert not admitted.dropped
        await app.canonical_uow.append_inbound(admitted.message, admitted)

        # Intercept processor.handle to persist via canonical ingress/uow without LLM calls.
        replayed_ids: list[str] = []
        racing = asyncio.Barrier(2)

        class _RecordingProcessor:
            async def handle(self, inbound: Any, sender: Any) -> ProcessResult:
                admitted = await app.canonical_ingress.pre_admit(
                    getattr(sender, "bot", None), inbound
                )
                assert not admitted.dropped, f"unexpected drop: {admitted.reason}"
                if inbound.native_message_id in ("502", "503"):
                    await racing.wait()
                appended = await app.canonical_uow.append_inbound(admitted.message, admitted)
                if not appended.created:
                    return ProcessResult(False, reason="duplicate_delivery")
                replayed_ids.append(str(inbound.native_message_id))
                if inbound.native_message_id in ("502", "503"):
                    await sender.send(OutboundMessage(text="recorded"))
                return ProcessResult(True, sent_messages=0, reason="recorded")

        recorder = _RecordingProcessor()

        # Live ingest msg 301 (with live URL rkey=LIVE) and msg 302 from person_forgotten
        for msg_id, uid, text, img_url in (
            (301, 9001, "already live", "https://img.example/a?rkey=LIVE"),
            (302, 9002, "to be forgotten", None),
        ):
            segs: list[dict[str, Any]] = [{"type": "text", "data": {"text": text}}]
            if img_url:
                segs.append({"type": "image", "data": {"file": "a.png", "url": img_url}})
            ev = GroupMessageEvent.model_validate(
                {
                    "time": int((now - timedelta(seconds=10)).timestamp()),
                    "self_id": 8000,
                    "post_type": "message",
                    "message_type": "group",
                    "sub_type": "normal",
                    "message_id": msg_id,
                    "group_id": 2001,
                    "user_id": uid,
                    "message": segs,
                    "raw_message": text,
                    "font": 0,
                    "sender": {"user_id": uid, "nickname": f"u{uid}"},
                }
            )
            ev.original_message = Message(ev.message)
            await recorder.handle(normalize_event(ev), OneBotSender(pre_bot, ev))

        # Erase person_forgotten through real production forget path
        # (leaves CanonicalEventReceiptModel for 302, deletes ChatEventModel!)
        async with database.read_session() as reader:
            prepared_forget = await app.people.prepare_person_forget(
                person_forgotten, session=reader
            )
        assert prepared_forget is not None
        async with database.immediate_session() as writer:
            await app.people.apply_person_forget(writer, prepared_forget)
        replayed_ids.clear()

        # Simulate disconnect at T - 60s
        app.onebot_monitor.on_disconnect(pre_bot)
        app.gateway_registry.disconnect(pre_bot)
        app.onebot_monitor._disconnected_at["8000"] = disconnect_time

        # Reconnect with history containing missed, duplicate, self, old, pre-gen, forgetme, erased
        history_map: dict[tuple[str, int], Any] = {
            ("group", 2001): [
                # Pre-disconnect old message -> filtered
                {
                    "message_id": 299,
                    "time": int((now - timedelta(minutes=5)).timestamp()),
                    "user_id": 9001,
                    "group_id": 2001,
                    "message": [{"type": "text", "data": {"text": "too old"}}],
                    "sender": {"user_id": 9001, "nickname": "u9001"},
                },
                # Before /ai new generation anchor (T-20s) -> filtered
                {
                    "message_id": 300,
                    "time": int((now - timedelta(seconds=35)).timestamp()),
                    "user_id": 9001,
                    "group_id": 2001,
                    "message": [{"type": "text", "data": {"text": "before new"}}],
                    "sender": {"user_id": 9001, "nickname": "u9001"},
                },
                # Already ingested live with different rkey URL & sub_type -> deduped cleanly.
                {
                    "message_id": 301,
                    "time": int((now - timedelta(seconds=10)).timestamp()),
                    "user_id": 9001,
                    "group_id": 2001,
                    "sub_type": "anonymous",
                    "message": [
                        {"type": "text", "data": {"text": "already live"}},
                        {
                            "type": "image",
                            "data": {"file": "a.png", "url": "https://img.example/a?rkey=HISTORY"},
                        },
                    ],
                    "sender": {"user_id": 9001, "nickname": "u9001"},
                },
                # Privacy-erased receipt (302) -> skipped cleanly without receipt_conflict!
                {
                    "message_id": 302,
                    "time": int((now - timedelta(seconds=10)).timestamp()),
                    "user_id": 9002,
                    "group_id": 2001,
                    "message": [{"type": "text", "data": {"text": "to be forgotten"}}],
                    "sender": {"user_id": 9002, "nickname": "u9002"},
                },
                # Self-sent outbound message -> filtered
                {
                    "message_id": 303,
                    "time": int((now - timedelta(seconds=8)).timestamp()),
                    "user_id": 8000,
                    "group_id": 2001,
                    "message": [{"type": "text", "data": {"text": "self echo"}}],
                    "sender": {"user_id": 8000, "nickname": "Yuki"},
                },
                # /ai forgetme command -> MUST NEVER be replayed by catchup (C2)
                {
                    "message_id": 304,
                    "time": int((now - timedelta(seconds=6)).timestamp()),
                    "user_id": 9001,
                    "group_id": 2001,
                    "message": [{"type": "text", "data": {"text": "/ai forgetme"}}],
                    "sender": {"user_id": 9001, "nickname": "u9001"},
                },
                # GENUINELY MISSED group message -> MUST be replayed once!
                {
                    "message_id": -305,
                    "time": int((now - timedelta(seconds=5)).timestamp()),
                    "user_id": 9001,
                    "group_id": 2001,
                    "message": [{"type": "text", "data": {"text": "missed in group"}}],
                    "sender": {"user_id": 9001, "nickname": "u9001"},
                },
            ],
            # Paused group 2002 must NOT even be fetched/replayed
            ("group", 2002): [
                {
                    "message_id": 401,
                    "time": int((now - timedelta(seconds=5)).timestamp()),
                    "user_id": 9001,
                    "group_id": 2002,
                    "message": [{"type": "text", "data": {"text": "paused group"}}],
                    "sender": {"user_id": 9001, "nickname": "u9001"},
                }
            ],
            # Failing group 2003 throws error -> isolated, must not block private catchup!
            ("group", 2003): RuntimeError("onebot_timeout"),
            # GENUINELY MISSED private message + malformed time item (L1) -> must not crash sort
            ("private", 9001): [
                {
                    "message_id": 500,
                    "time": "malformed-time",
                    "user_id": 9001,
                    "message": [{"type": "text", "data": {"text": "bad time"}}],
                    "sender": {"user_id": 9001, "nickname": "u9001"},
                },
                {
                    "message_id": 501,
                    "time": int((now - timedelta(seconds=4)).timestamp()),
                    "user_id": 9001,
                    "message": [{"type": "text", "data": {"text": "missed in private"}}],
                    "sender": {"user_id": 9001, "nickname": "u9001"},
                },
            ],
        }
        bot2 = _FakeBot("8000", history_map)
        app.gateway_registry.connect(bot2, provider_id="snowluma", presence_id=presence_id)
        app.onebot_monitor.on_connect(bot2)

        catchup = OneBotReconnectCatchup(
            database=database,
            settings=app.settings,
            registry=app.gateway_registry,
            monitor=app.onebot_monitor,
            processor_provider=lambda: recorder,
            settle_seconds=0.0,
            max_private_targets=1,
        )
        # H3: out-of-order cancel for old_bot must NOT cancel new_bot's scheduled catchup task
        slow_catchup = OneBotReconnectCatchup(
            database=database,
            settings=app.settings,
            registry=app.gateway_registry,
            monitor=app.onebot_monitor,
            processor_provider=lambda: recorder,
            settle_seconds=5.0,
        )
        scheduled_task = slow_catchup.schedule(bot2, presence_id=presence_id)
        assert scheduled_task is not None
        slow_catchup.cancel_for_presence(presence_id, bot=pre_bot)
        assert not scheduled_task.cancelled()
        slow_catchup.cancel_for_presence(presence_id, bot=bot2)
        await asyncio.gather(scheduled_task, return_exceptions=True)
        assert scheduled_task.cancelled()

        # H2: in-process disconnect older than max_age (48h) clamps since to now - max_age
        app.onebot_monitor._disconnected_at["8000"] = now - timedelta(hours=48)
        old_since, _acc, _targets = await catchup._load_plan(presence_id, "8000")
        assert old_since is not None
        assert old_since >= now - timedelta(seconds=3605)
        app.onebot_monitor._disconnected_at["8000"] = disconnect_time

        report1 = await catchup.run_for_connection(bot2, presence_id=presence_id)
        # Second catchup run on the same history must replay ZERO duplicates
        report2 = await catchup.run_for_connection(bot2, presence_id=presence_id)

        assert report1.targets_checked == 3  # two enabled, addressable groups and one peer
        assert app.onebot_monitor.disconnected_at("8000") == disconnect_time
        assert replayed_ids == ["-305", "501"]
        assert report1.messages_replayed == 2
        assert report1.target_errors == 1
        assert report1.messages_skipped_duplicate >= 2
        assert report2.messages_replayed == 0

        # A late live delivery after the replay also deduplicates.
        live_dup_ev = PrivateMessageEvent.model_validate(
            {
                "time": int((now - timedelta(seconds=4)).timestamp()),
                "self_id": 8000,
                "post_type": "message",
                "message_type": "private",
                "sub_type": "friend",
                "message_id": 501,
                "user_id": 9001,
                "message": [{"type": "text", "data": {"text": "missed in private"}}],
                "raw_message": "missed in private",
                "font": 0,
                "sender": {"user_id": 9001, "nickname": "u9001"},
            }
        )
        live_dup_ev.original_message = Message(live_dup_ev.message)
        live_dup_result = await recorder.handle(
            normalize_event(live_dup_ev), OneBotSender(bot2, live_dup_ev)
        )
        assert live_dup_result.reason == "duplicate_delivery"

        async with database.read_session() as session:
            count_305 = await session.scalar(
                select(func.count(ChatEventModel.id)).where(
                    ChatEventModel.native_message_id == "-305"
                )
            )
            count_501 = await session.scalar(
                select(func.count(ChatEventModel.id)).where(
                    ChatEventModel.native_message_id == "501"
                )
            )
            receipt_302 = await session.scalar(
                select(func.count(CanonicalEventReceiptModel.id)).where(
                    CanonicalEventReceiptModel.ingress_key == "302"
                )
            )
        assert count_305 == 1 and count_501 == 1 and receipt_302 == 1

        # Both deliveries must have pre-admitted the same event before either
        # writes its receipt. Use the real SQLite writer, sending only to FakeBot.
        races = []
        for message_id, sub_type in ((502, "friend"), (503, "other")):
            live = live_dup_ev.model_copy(update={"message_id": message_id})
            history_map[("private", 9001)] = [
                {
                    **history_map[("private", 9001)][-1],
                    "message_id": message_id,
                    "sub_type": sub_type,
                }
            ]
            async with asyncio.timeout(10):
                result, report = await asyncio.gather(
                    recorder.handle(normalize_event(live), OneBotSender(bot2, live)),
                    catchup.run_for_connection(bot2, presence_id=presence_id),
                )
            replies = sum(item["event_id"] == message_id for item in bot2.sent)
            assert replayed_ids.count(str(message_id)) == replies == 1
            assert int(result.reason == "recorded") + report.messages_replayed == 1
            assert report.target_errors == 1  # unrelated failing group only
            races.append({"sub_type": sub_type, "live": result.reason, "replies": replies})

        # A different payload must not be accepted as a compatible replay, even
        # when the platform changed its delivery sub_type.
        conflict = live_dup_ev.model_copy(update={"sub_type": "other"})
        conflict.original_message = Message("altered")
        with pytest.raises(CanonicalIdentityError) as error:
            await recorder.handle(normalize_event(conflict), OneBotSender(bot2, conflict))
        assert error.value.category == "receipt_conflict"

        # An RPC result for another conversation must not cross its original scope.
        history_map[("private", 9001)] = [
            {**history_map[("private", 9001)][-1], "message_id": 504, "font": "bad"},
            {**history_map[("private", 9001)][-1], "message_id": 505, "user_id": 9002},
            {**history_map[("private", 9001)][-1], "message_id": 507, "sender": {"user_id": 9002}},
        ]
        history_map[("group", 2001)] = [
            {**history_map[("group", 2001)][-1], "message_id": 506, "group_id": 2002}
        ]
        history_map[("group", 2003)] = []  # The real API failure has cleared.
        filtered = await catchup.run_for_connection(bot2, presence_id=presence_id)
        assert filtered.target_errors == 0
        assert app.onebot_monitor.disconnected_at("8000") is None
        assert filtered.messages_skipped_filtered == 4 and filtered.messages_replayed == 0

        _write_artifact(
            "onebot-catchup-e2e.json",
            {
                "replayed_ids": replayed_ids,
                "first_pass": {
                    "targets_checked": report1.targets_checked,
                    "replayed": report1.messages_replayed,
                    "duplicates": report1.messages_skipped_duplicate,
                    "filtered": report1.messages_skipped_filtered,
                    "target_errors": report1.target_errors,
                },
                "second_pass_replayed": report2.messages_replayed,
                "after_api_recovery_errors": filtered.target_errors,
                "live_dup_reason": live_dup_result.reason,
                "concurrent": races,
            },
        )
    finally:
        await app.close()


@pytest.mark.parametrize(
    "gap", ["cold", "cold_retry", "short_retry", "notice", "heartbeat", "probe", "stalled"]
)
async def test_onebot_recovery_window_e2e(database, tmp_path, gap: str) -> None:
    """A new live message or a short-lived connection must not move an open gap."""
    from tests.support.model_profiles import write_fake_profiles

    from yuki.container import ApplicationContainer

    app = ApplicationContainer(
        make_settings(
            database.url,
            plugin_system_enabled=False,
            model_profiles_file=write_fake_profiles(tmp_path / "models.toml"),
            onebot_access_token=TOKEN,
        ),
        database=database,
    )
    now = datetime.now(UTC)
    monitor = app.onebot_monitor
    catchup = app.onebot_catchup
    catchup._settle_seconds = 0
    history: list[dict[str, Any]] = []
    received: list[str] = []

    def message(peer: int, key: int, age: int) -> dict[str, Any]:
        return {
            "time": int((now - timedelta(minutes=age)).timestamp()),
            "self_id": 8000,
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "message_id": key,
            "sender": {"user_id": peer},
            "user_id": peer,
            "message": "hello",
            "raw_message": "hello",
            "font": 0,
        }

    class Gateway:
        self_id = "8000"

        async def call_api(self, action: str, **params: Any) -> Any:
            if action == "get_status":
                return {"online": True, "good": True}
            assert action == "get_friend_msg_history"
            return {"messages": history if params["user_id"] == 9001 else []}

    async def record(inbound: Any, sender: Any) -> ProcessResult:
        admitted = await app.canonical_ingress.pre_admit(sender.bot, inbound)
        assert not admitted.dropped
        result = await app.canonical_uow.append_inbound(admitted.message, admitted)
        assert result.created
        received.append(inbound.native_message_id)
        return ProcessResult(True, reason="recorded")

    async def live(peer: int, key: int, age: int) -> None:
        event = PrivateMessageEvent.model_validate(message(peer, key, age))
        event.original_message = Message(event.message)
        await record(normalize_event(event), OneBotSender(bot, event))

    try:
        app.processor.handle = record
        async with database.immediate_session() as session:
            presence = await ensure_presence(session, "8000", now=now - timedelta(hours=1))
        bot = Gateway()
        app.gateway_registry.connect(bot, provider_id="snowluma", presence_id=presence)
        monitor.on_connect(bot)
        await live(9001, 701, 20)
        async with database.immediate_session() as session:
            seed = await session.scalar(select(ChatEventModel))
            assert seed is not None
            seed.observed_at = seed.occurred_at
        if not gap.startswith("cold"):
            await catchup.run_for_connection(bot, presence_id=presence)
        retired = None
        if gap.endswith("retry"):
            if gap == "short_retry":
                monitor._disconnected_at["8000"] = now - timedelta(minutes=10)
            interrupted = catchup.schedule(bot, presence_id=presence)
            monitor.on_disconnect(bot)
            app.gateway_registry.disconnect(bot)
            assert interrupted is not None
            if gap == "short_retry":
                catchup.cancel_for_presence(presence, bot=bot)
                with pytest.raises(asyncio.CancelledError):
                    await interrupted
            else:
                retired = bot
                await interrupted
            bot = Gateway()
            app.gateway_registry.connect(bot, provider_id="snowluma", presence_id=presence)
            monitor.on_connect(bot)

        await live(9002, 702, 0)
        history.append(message(9001, 703, 5))
        if gap in {"notice", "heartbeat", "probe", "stalled"}:
            if gap == "stalled":
                monitor.record_heartbeat(bot, status={"online": True, "good": False})
            else:
                monitor.record_bot_status(bot, online=False)
            assert monitor.disconnected_at("8000") is not None
            monitor._disconnected_at["8000"] = now - timedelta(minutes=10)
            if gap == "notice":
                monitor.record_bot_status(bot, online=True)
            elif gap in {"heartbeat", "stalled"}:
                monitor.record_heartbeat(bot, status={"online": True, "good": True})
            else:
                assert await monitor._probe_status_api(bot, "8000")
            pending = catchup._tasks[presence][1]
            # Repeated login notices and healthy heartbeats describe one recovery.
            monitor.record_bot_status(bot, online=True)
            monitor.record_heartbeat(bot, status={"online": True, "good": True})
            assert catchup._tasks[presence][1] is pending
            await pending
            monitor.record_heartbeat(bot, status={"online": True, "good": True})
            assert presence not in catchup._tasks
        elif retired is not None:
            pending = catchup.schedule(bot, presence_id=presence)
            assert pending is not None
            # NoneBot can finish the old disconnect hook after the replacement connects.
            catchup.cancel_for_presence(presence, bot=retired)
            monitor.record_bot_status(retired, online=False)
            monitor.record_bot_status(retired, online=True)
            assert catchup._tasks[presence][1] is pending
            await pending
        else:
            await catchup.run_for_connection(bot, presence_id=presence)
        _write_artifact(f"recovery-{gap}.json", {"gap": gap, "received": received})
        assert received == ["701", "702", "703"]
        monitor.on_disconnect(bot)
        assert monitor.disconnected_at("8000") >= now
        app.gateway_registry.disconnect(bot)
        monitor.record_bot_status(bot, online=False)
        monitor.record_bot_status(bot, online=True)
        assert presence not in catchup._tasks
    finally:
        await app.close()


def test_compose_runtime_volume_mem_limit_setup_disable_and_script_e2e(
    tmp_path: Path, compose_command: list[str]
) -> None:
    """F3, F4.1, F5.1: Compose ro volume, mem_limit, render config, disable, deploy/snowluma.sh."""
    for name in ("docker-compose.yml", "docker-compose.local.yml"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    shutil.copyfile(ROOT / ".env.example", tmp_path / ".env")
    (tmp_path / "deploy").mkdir()
    shutil.copyfile(ROOT / "deploy/snowluma.sh", tmp_path / "deploy/snowluma.sh")
    (tmp_path / "deploy/snowluma.sh").chmod(0o755)

    # 1. Compose config across base and local override: snowluma-runtime volume (:ro on snowluma),
    # mem_limit default 4g and 0 unlimited, healthcheck present, lifecycle env vars present.
    base_env = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "SNOWLUMA_"))}
    for files in (["docker-compose.yml"], ["docker-compose.yml", "docker-compose.local.yml"]):
        args = [arg for f in files for arg in ("--file", f)]
        rendered = subprocess.run(
            [
                *compose_command,
                "--project-directory",
                str(tmp_path),
                *args,
                "--profile",
                "snowluma",
                "config",
                "--format",
                "json",
            ],
            cwd=tmp_path,
            env={**base_env, "SNOWLUMA_IMAGE": "snowluma:owned"},
            capture_output=True,
            text=True,
            check=True,
        )
        cfg = json.loads(rendered.stdout)
        bot_vols = {v["target"]: v for v in cfg["services"]["bot"]["volumes"]}
        sl_vols = {v["target"]: v for v in cfg["services"]["snowluma"]["volumes"]}
        assert bot_vols["/run/yuki-snowluma-runtime"]["source"] == "snowluma-runtime"
        assert not bot_vols["/run/yuki-snowluma-runtime"].get("read_only")
        assert sl_vols["/usr/local/lib/yuki-snowluma"]["source"] == "snowluma-runtime"
        assert sl_vols["/usr/local/lib/yuki-snowluma"].get("read_only") is True
        assert int(cfg["services"]["snowluma"]["mem_limit"]) == 4 * 1024 * 1024 * 1024
        assert "healthcheck" in cfg["services"]["snowluma"]
        options = cfg["services"]["snowluma"]["environment"]
        assert options["SNOWLUMA_MEMORY_SOFT_LIMIT_MIB"] == "0"
        assert options["SNOWLUMA_RESTART_INTERVAL_HOURS"] == "0"

    # SNOWLUMA_MEMORY_LIMIT=0 renders validly with no hard limit
    unlimited = subprocess.run(
        [
            *compose_command,
            "--project-directory",
            str(tmp_path),
            "--profile",
            "snowluma",
            "config",
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env={
            **base_env,
            "SNOWLUMA_IMAGE": "snowluma:owned",
            "SNOWLUMA_MEMORY_LIMIT": "0",
            "SNOWLUMA_MEMORY_SOFT_LIMIT_MIB": "1920",
            "SNOWLUMA_RESTART_INTERVAL_HOURS": "72",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    custom = json.loads(unlimited.stdout)["services"]["snowluma"]
    assert "mem_limit" not in custom
    assert custom["environment"]["SNOWLUMA_MEMORY_SOFT_LIMIT_MIB"] == "1920"
    assert custom["environment"]["SNOWLUMA_RESTART_INTERVAL_HOURS"] == "72"

    # 2. render-snowluma-config uses reconnectIntervalMs=5000 and preserves non-yuki wsClients
    onebot_path = tmp_path / "snowluma-data" / "config" / "onebot.json"
    onebot_path.parent.mkdir(parents=True)
    onebot_path.write_text(
        json.dumps({"networks": {"wsClients": [{"name": "other", "url": "ws://other:1234"}]}}),
        encoding="utf-8",
    )
    _render_snowluma_config(
        make_settings("sqlite+aiosqlite:///:memory:", onebot_access_token=TOKEN), onebot_path
    )
    rendered_onebot = json.loads(onebot_path.read_text(encoding="utf-8"))
    by_name = {c["name"]: c for c in rendered_onebot["networks"]["wsClients"]}
    assert by_name["other"]["url"] == "ws://other:1234"
    assert by_name["yuki"]["reconnectIntervalMs"] == 5000

    # 3. enable_snowluma -> disable_snowluma preserves image, token, VNC, other profiles & data.
    paths = SetupPaths(tmp_path)
    doc = EnvironmentDocument(paths.env.read_text(encoding="utf-8"))
    paths.env.write_text(doc.merge({"COMPOSE_PROFILES": "custom-ext"}), encoding="utf-8")
    (tmp_path / "snowluma-qq-config").mkdir()
    marker = tmp_path / "snowluma-qq-config" / "keep.txt"
    marker.write_text("login-data", encoding="utf-8")
    enable_snowluma(paths, "registry.example/me/snowluma:2.1.1")
    enabled_vals = EnvironmentDocument.load(paths).values()
    assert "snowluma" in enabled_vals["COMPOSE_PROFILES"]
    assert "custom-ext" in enabled_vals["COMPOSE_PROFILES"]
    assert enabled_vals["SNOWLUMA_VNC_HOST"] == "snowluma"
    saved_token = enabled_vals["ONEBOT_ACCESS_TOKEN"]
    saved_vnc = enabled_vals["SNOWLUMA_VNC_PASSWORD"]

    disable_snowluma(paths)
    disabled_vals = EnvironmentDocument.load(paths).values()
    assert "snowluma" not in disabled_vals["COMPOSE_PROFILES"]
    assert "custom-ext" in disabled_vals["COMPOSE_PROFILES"]
    assert disabled_vals["SNOWLUMA_VNC_HOST"] == ""
    assert disabled_vals["SNOWLUMA_IMAGE"] == "registry.example/me/snowluma:2.1.1"
    assert disabled_vals["ONEBOT_ACCESS_TOKEN"] == saved_token
    assert disabled_vals["SNOWLUMA_VNC_PASSWORD"] == saved_vnc
    assert marker.read_text(encoding="utf-8") == "login-data"
    # L3: non-finite restart interval hours (nan / inf) are rejected by setup validator
    for bad_interval in ("nan", "inf", "-1"):
        with pytest.raises(SetupValidationError):
            _validate_snowluma_lifecycle_configuration(
                {**enabled_vals, "SNOWLUMA_RESTART_INTERVAL_HOURS": bad_interval}
            )

    # 4. deploy/snowluma.sh independent subcommands with stub docker binary
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    log_file = tmp_path / "docker-calls.log"
    stub = stub_bin / "docker"
    stub.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "' + str(log_file) + '"\n'
        'case "$*" in\n'
        '  *"$FAIL_ON"*) exit 29 ;;\n'
        '  *"ps -a -q snowluma"*) printf "cid-snowluma\\n" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    stub_env = {**os.environ, "PATH": f"{stub_bin}:/usr/bin:/bin", "FAIL_ON": "never"}
    for fail_on in ("--disable", "stop snowluma", "rm -f snowluma"):
        failed = subprocess.run(
            ["sh", "deploy/snowluma.sh", "disable"],
            cwd=tmp_path,
            env={**stub_env, "FAIL_ON": fail_on},
            capture_output=True,
            text=True,
            check=False,
        )
        assert failed.returncode == 29
        attempted = log_file.read_text(encoding="utf-8").splitlines()
        assert fail_on in attempted[-1]
        if fail_on == "--disable":
            assert not any("stop snowluma" in c or "rm -f snowluma" in c for c in attempted)
        log_file.unlink()
    for sub in (["start"], ["stop"], ["restart"], ["disable"]):
        res = subprocess.run(
            ["sh", "deploy/snowluma.sh", *sub],
            cwd=tmp_path,
            env=stub_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert res.returncode == 0
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert "compose up -d --no-deps snowluma" in calls
    assert "compose --profile snowluma stop snowluma" in calls
    assert "compose up -d --no-deps --force-recreate snowluma" in calls
    # A deployment with an older Bot must reject --disable before stopping QQ.
    idx_setup_disable = next(
        i for i, c in enumerate(calls) if "setup snowluma --deployment-root /deploy --disable" in c
    )
    idx_stop = calls.index("compose --profile snowluma stop snowluma", idx_setup_disable)
    idx_rm = calls.index("compose --profile snowluma rm -f snowluma")
    idx_bot = calls.index("compose up -d --no-deps bot")
    assert idx_setup_disable < idx_stop < idx_rm < idx_bot

    _write_artifact(
        "snowluma-compose-and-script-e2e.json",
        {
            "reconnect_interval_ms": by_name["yuki"]["reconnectIntervalMs"],
            "disable_preserves_data": marker.exists(),
            "script_calls": calls,
            "restart_defaults": {
                key: options[key]
                for key in ("SNOWLUMA_MEMORY_SOFT_LIMIT_MIB", "SNOWLUMA_RESTART_INTERVAL_HOURS")
            },
        },
    )


@pytest.mark.skipif(
    not _docker_image_present("yuki:arm64-snowluma-2.1.1"),
    reason="isolated real-container E2E requires local image yuki:arm64-snowluma-2.1.1",
)
def test_isolated_real_snowluma_container_relaunch_health_and_safe_restart_e2e(
    tmp_path: Path,
) -> None:
    """F1, F2.1/F2.2, F4.2/F4.3, C1: real Linux container E2E using yuki:arm64-snowluma-2.1.1.

    Uses a synthetic fake QQ script (zero real QQ launch, zero real account data, --network none)
    and a local in-container mock Bot lifecycle-state server to verify:
    1. Read-only /usr/local/lib/yuki-snowluma volume cannot be modified by snowluma user (C1).
    2. Fake QQ double setsid() relaunch stays single-process under supervisord (F1.1, F1.2).
    3. Pre-seeded foreign SingletonLock is cleaned on launch (F1.5).
    4. Multi-account extra QQ HOME stays isolated when primary QQ stops/relaunches (F1.6).
    5. healthcheck.py passes pre-login and detects duplicate main QQ / stopped program (F2.1, F2.2).
    6. supervisorctl stop qq kills setsid() relaunched QQ in <8s and cleans SingletonLock (F1.4).
    7. Crash with --type=renderer helper + mojo.<pid>.1.sock cleans helper & dead socket (F1.3).
    8. lifecycle_watchdog.py defers restart while Bot reports display_active=True / in_flight=1,
       then executes ordered safe restart once idle and obeys cooldown (F4.2, F4.3).
    """
    work_dir = ROOT / ".pytest_cache" / f"snowluma-e2e-{os.getpid()}-{int(time.time())}"
    work_dir.mkdir(parents=True, exist_ok=True)
    del tmp_path
    runtime_dir = work_dir / "runtime"
    materialize_snowluma_runtime(runtime_dir)
    data_dir = work_dir / "snowluma-data"
    qq_cfg = work_dir / "qq-config"
    qq_data = work_dir / "qq-data"
    extra_accounts = work_dir / "extra-accounts"
    for d in (data_dir / "config", qq_cfg / "QQ", qq_data, extra_accounts / "qq2"):
        d.mkdir(parents=True, exist_ok=True)
    # Seed stale foreign-hostname SingletonLock (F1.5)
    (qq_cfg / "QQ" / "SingletonLock").symlink_to("dead-foreign-container-99999")
    # Seed onebot.json pointing at our in-container mock Bot lifecycle server (127.0.0.1:18080)
    (data_dir / "config" / "onebot.json").write_text(
        json.dumps(
            {
                "networks": {
                    "wsClients": [
                        {
                            "name": "yuki",
                            "enabled": True,
                            "url": "ws://127.0.0.1:18080/onebot/v11/snowluma/ws",
                            "accessToken": TOKEN,
                            "reconnectIntervalMs": 5000,
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    # Write synthetic fake QQ executable (supports setsid relaunch, helper child, crash trigger)
    fake_qq = work_dir / "fake-qq"
    fake_qq.write_text(
        "#!/usr/bin/env python3\n"
        "import os, signal, socket, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "home = Path(os.environ.get('HOME', '/app'))\n"
        "ctrl = home / '.fake_qq_ctrl'\n"
        "ctrl.mkdir(parents=True, exist_ok=True)\n"
        "cfg_qq = home / '.config' / 'QQ'\n"
        "cfg_qq.mkdir(parents=True, exist_ok=True)\n"
        "if (cfg_qq / 'SingletonLock').exists() or (cfg_qq / 'SingletonLock').is_symlink():\n"
        "    # Real Electron refuses to start if stale SingletonLock was not cleaned!\n"
        "    sys.stderr.write('FATAL: stale SingletonLock present\\n')\n"
        "    sys.exit(42)\n"
        "(cfg_qq / 'SingletonLock').write_text(f'host-{os.getpid()}')\n"
        "(ctrl / 'current_pid').write_text(str(os.getpid()))\n"
        "gen = int(os.environ.get('FAKE_QQ_GEN', '0'))\n"
        "(ctrl / 'gen').write_text(str(gen))\n"
        "running = True\n"
        "def _stop(_s, _f):\n"
        "    global running\n"
        "    running = False\n"
        "signal.signal(signal.SIGTERM, _stop)\n"
        "while running:\n"
        "    relaunch_flag = ctrl / 'do_relaunch'\n"
        "    if relaunch_flag.exists():\n"
        "        relaunch_flag.unlink(missing_ok=True)\n"
        "        (cfg_qq / 'SingletonLock').unlink(missing_ok=True)\n"
        "        env = dict(os.environ, FAKE_QQ_GEN=str(gen + 1))\n"
        "        subprocess.Popen(\n"
        "            [os.path.realpath(__file__), *sys.argv[1:]],\n"
        "            env=env,\n"
        "            start_new_session=True,\n"
        "        )\n"
        "        time.sleep(0.2)\n"
        "        sys.exit(0)\n"
        "    crash_flag = ctrl / 'do_crash'\n"
        "    if crash_flag.exists():\n"
        "        crash_flag.unlink(missing_ok=True)\n"
        "        subprocess.Popen(\n"
        "            [sys.executable, '-c', 'import time; time.sleep(60)', '--type=renderer']\n"
        "        )\n"
        "        rdir = Path(os.environ.get('SNOWLUMA_HOOK_RUNTIME_DIR', '/tmp'))\n"
        "        sock_path = rdir / f'mojo.{os.getpid()}.1.sock'\n"
        "        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
        "        try:\n"
        "            s.bind(str(sock_path))\n"
        "        except OSError:\n"
        "            pass\n"
        "        time.sleep(0.15)\n"
        "        os._exit(7)\n"
        "    time.sleep(0.1)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_qq.chmod(0o755)

    # In-container mock Bot lifecycle-state HTTP server (127.0.0.1:18080)
    mock_bot = work_dir / "mock-bot-state.py"
    mock_bot.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "from pathlib import Path\n"
        "STATE = Path('/tmp/mock-bot-lifecycle.json')\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        if self.headers.get('Authorization') != 'Bearer " + TOKEN + "':\n"
        "            self.send_response(401)\n"
        "            self.end_headers()\n"
        "            return\n"
        "        default = {\n"
        "            'connected': True, 'online': True, 'good': True,\n"
        "            'in_flight_count': 0, 'quiet_seconds': 300, 'display_active': False,\n"
        "        }\n"
        "        data = json.loads(STATE.read_text()) if STATE.exists() else default\n"
        "        body = json.dumps(data).encode()\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.end_headers()\n"
        "        self.wfile.write(body)\n"
        "    def log_message(self, *a): pass\n"
        "HTTPServer(('127.0.0.1', 18080), H).serve_forever()\n",
        encoding="utf-8",
    )
    mock_bot.chmod(0o755)

    active_bot_json = json.dumps(
        {
            "connected": True,
            "online": True,
            "good": True,
            "in_flight_count": 0,
            "quiet_seconds": 0,
            "display_active": True,
        }
    )
    idle_bot_json = json.dumps(
        {
            "connected": True,
            "online": True,
            "good": True,
            "in_flight_count": 0,
            "quiet_seconds": 300,
            "display_active": False,
        }
    )

    container_name = f"yuki-snowluma-e2e-{os.getpid()}-{int(time.time())}"
    evidence: dict[str, object] = {"container": container_name}
    try:
        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--init",
                "--cap-add=SYS_PTRACE",
                "--name",
                container_name,
                "--network",
                "none",
                "-e",
                "VNC_PASSWD=e2e-isolated-vnc-pass",
                "-e",
                "SNOWLUMA_REAL_QQ_BIN=/opt/fake-qq/fake-qq",
                "-e",
                "SNOWLUMA_HOOK_AUTOLOAD=0",
                "-e",
                "SNOWLUMA_EXTRA_QQ_HOMES=/app/qq-accounts/qq2",
                "-e",
                "SNOWLUMA_LIFECYCLE_TICK_SECONDS=1",
                "-e",
                "SNOWLUMA_MEMORY_SOFT_LIMIT_MIB=0",
                "-e",
                "SNOWLUMA_RESTART_INTERVAL_HOURS=0.001",  # ~3.6s for fast periodic restart test
                "-e",
                "SNOWLUMA_RESTART_QUIET_SECONDS=60",
                "-e",
                # An obsolete deployment setting must not skip a busy/unknown Bot.
                "SNOWLUMA_RESTART_MAX_DEFER_SECONDS=0",
                "-e",
                "SNOWLUMA_RESTART_COOLDOWN_SECONDS=600",
                "-v",
                f"{runtime_dir}:/usr/local/lib/yuki-snowluma:ro",
                "-v",
                f"{fake_qq}:/opt/fake-qq/fake-qq:ro",
                "-v",
                f"{mock_bot}:/opt/fake-qq/mock-bot-state.py:ro",
                "-v",
                f"{data_dir}:/app/data",
                "-v",
                f"{qq_cfg}:/app/.config",
                "-v",
                f"{qq_data}:/app/.local/share",
                "-v",
                f"{extra_accounts}:/app/qq-accounts",
                "--entrypoint",
                "/bin/sh",
                "yuki:arm64-snowluma-2.1.1",
                "-ec",
                f"echo '{active_bot_json}' > /tmp/mock-bot-lifecycle.json\n"
                "python3 /opt/fake-qq/mock-bot-state.py &\n"
                "exec /usr/local/lib/yuki-snowluma/entrypoint.sh",
            ],
            check=True,
            capture_output=True,
            text=True,
        )

        def _exec(
            cmd: str, *, user: str = "root", check: bool = True
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["docker", "exec", "-u", user, container_name, "/bin/sh", "-c", cmd],
                capture_output=True,
                text=True,
                check=check,
            )

        # Wait until healthcheck.py reports healthy (F1.5 SingletonLock cleanup + F2.2 pre-login)
        health_json: dict[str, Any] = {}
        for _ in range(45):
            res = _exec("python3 /usr/local/lib/yuki-snowluma/healthcheck.py --json", check=False)
            if res.stdout.strip():
                health_json = json.loads(res.stdout)
                if res.returncode == 0 and health_json.get("healthy"):
                    break
            time.sleep(1.0)
        if health_json.get("healthy") is not True:
            logs = subprocess.run(
                ["docker", "logs", container_name], capture_output=True, text=True, check=False
            )
            pytest.fail(
                f"container never healthy: {health_json}\n"
                f"stdout:\n{logs.stdout[-2000:]}\nstderr:\n{logs.stderr[-2000:]}"
            )
        assert len(health_json["qq_mains_by_home"].get("/app", [])) == 1
        assert len(health_json["qq_mains_by_home"].get("/app/qq-accounts/qq2", [])) == 1
        evidence["initial_health"] = health_json

        # C1: unprivileged snowluma user CANNOT modify /usr/local/lib/yuki-snowluma
        tamper = _exec("touch /usr/local/lib/yuki-snowluma/pwned", user="snowluma", check=False)
        assert tamper.returncode != 0
        evidence["runtime_ro_enforced"] = True

        # L7: duplicate main QQ in same HOME is detected by healthcheck.py as duplicate_qq_process
        saved_pid = _exec("cat /app/.fake_qq_ctrl/current_pid").stdout.strip()
        _exec(
            "rm -f /app/.config/QQ/SingletonLock && "
            "HOME=/app /opt/fake-qq/fake-qq >/dev/null 2>&1 & echo $! > /tmp/dup_qq.pid",
            user="snowluma",
        )
        time.sleep(0.5)
        dup_health = json.loads(
            _exec("python3 /usr/local/lib/yuki-snowluma/healthcheck.py --json", check=False).stdout
        )
        _exec(
            f"kill -9 $(cat /tmp/dup_qq.pid) 2>/dev/null || true; rm -f /tmp/dup_qq.pid; "
            f"printf '%s' '{saved_pid}' > /app/.fake_qq_ctrl/current_pid"
        )
        time.sleep(0.3)
        assert dup_health["healthy"] is False
        assert "duplicate_qq_process" in dup_health["reasons"]
        evidence["duplicate_qq_detected"] = dup_health["reasons"]

        # F1.1 & F1.2: Trigger TWO consecutive setsid() relaunches on primary QQ
        extra_pid_before = health_json["qq_mains_by_home"]["/app/qq-accounts/qq2"][0]
        pid_gen0 = int(_exec("cat /app/.fake_qq_ctrl/current_pid").stdout.strip())
        for expected_gen in (1, 2):
            _exec("touch /app/.fake_qq_ctrl/do_relaunch", user="snowluma")
            for _ in range(30):
                gen = int(_exec("cat /app/.fake_qq_ctrl/gen").stdout.strip())
                if gen == expected_gen:
                    break
                time.sleep(0.2)
            assert int(_exec("cat /app/.fake_qq_ctrl/gen").stdout.strip()) == expected_gen
        time.sleep(1.0)
        pid_gen2 = int(_exec("cat /app/.fake_qq_ctrl/current_pid").stdout.strip())
        assert pid_gen2 != pid_gen0
        relaunch_health = json.loads(
            _exec("python3 /usr/local/lib/yuki-snowluma/healthcheck.py --json").stdout
        )
        assert relaunch_health["healthy"] is True
        assert relaunch_health["supervisor_programs"]["qq"] == "RUNNING"
        assert relaunch_health["qq_mains_by_home"]["/app"] == [pid_gen2]
        # F1.6: extra QQ account untouched
        assert relaunch_health["qq_mains_by_home"]["/app/qq-accounts/qq2"] == [extra_pid_before]
        evidence["relaunch"] = {
            "pid_gen0": pid_gen0,
            "pid_gen2": pid_gen2,
            "supervisor_qq": relaunch_health["supervisor_programs"]["qq"],
            "extra_pid_preserved": extra_pid_before,
        }

        # F1.3: Crash with --type=renderer helper + mojo.<pid>.1.sock -> cleaned & restarted.
        _exec("touch /app/.fake_qq_ctrl/do_crash", user="snowluma")
        restarted_pid = pid_gen2
        for _ in range(40):
            cur = _exec("cat /app/.fake_qq_ctrl/current_pid", check=False).stdout.strip()
            if cur.isdigit() and int(cur) != pid_gen2:
                restarted_pid = int(cur)
                break
            time.sleep(0.25)
        assert restarted_pid != pid_gen2
        leftover_helper = _exec("ps -ef | grep -- '--type=renderer' | grep -v grep", check=False)
        assert leftover_helper.stdout.strip() == ""
        leftover_sock = _exec(f"ls /tmp/runtime-1000/mojo.{pid_gen2}.*.sock 2>/dev/null || true")
        assert leftover_sock.stdout.strip() == ""
        evidence["crash_recovery"] = {
            "crashed_pid": pid_gen2,
            "restarted_pid": restarted_pid,
            "helper_cleaned": True,
            "dead_socket_cleaned": True,
        }

        # F1.4: supervisorctl stop qq kills setsid()-relaunched QQ in <8s and cleans SingletonLock
        _exec("touch /app/.fake_qq_ctrl/do_relaunch", user="snowluma")
        for _ in range(30):
            if int(_exec("cat /app/.fake_qq_ctrl/gen").stdout.strip()) == 1:
                break
            time.sleep(0.2)
        t0 = time.monotonic()
        _exec("supervisorctl -c /etc/supervisord.conf stop qq")
        stop_elapsed = time.monotonic() - t0
        assert stop_elapsed < 8.5
        after_stop_health = json.loads(
            _exec("python3 /usr/local/lib/yuki-snowluma/healthcheck.py --json", check=False).stdout
        )
        assert after_stop_health["healthy"] is False
        assert after_stop_health["qq_mains_by_home"].get("/app", []) == []
        # Extra account still running!
        assert after_stop_health["qq_mains_by_home"].get("/app/qq-accounts/qq2") == [
            extra_pid_before
        ]
        lock_gone = _exec("test ! -e /app/.config/QQ/SingletonLock && echo gone").stdout.strip()
        assert lock_gone == "gone"
        _exec("supervisorctl -c /etc/supervisord.conf start qq")
        evidence["graceful_stop"] = {
            "elapsed_seconds": round(stop_elapsed, 2),
            "singleton_lock_cleaned": True,
            "unhealthy_while_stopped": not after_stop_health["healthy"],
        }

        # F4.2 & F4.3: Watchdog defers on display_active=True, then runs safe restart when idle.
        time.sleep(5.0)
        deferred_state = json.loads(_exec("cat /tmp/yuki-snowluma-lifecycle.json").stdout)
        assert deferred_state["restart_count"] == 0
        assert deferred_state["deferred_reason"] == "bot_display_active"

        # No response, an incomplete response, in-flight work and recent activity
        # all defer maintenance, even with the former max-defer set to zero.
        deferred = []
        idle = json.loads(idle_bot_json)
        for snapshot, reason in (
            (None, "bot_state_unknown"),
            ({}, "bot_state_unknown"),
            ({**idle, "in_flight_count": 1}, "bot_in_flight"),
            ({**idle, "quiet_seconds": 0}, "quiet_window"),
        ):
            _exec(f"echo '{json.dumps(snapshot)}' > /tmp/mock-bot-lifecycle.json")
            time.sleep(2)
            pending = json.loads(_exec("cat /tmp/yuki-snowluma-lifecycle.json").stdout)
            assert pending["status"] == "running"
            assert pending["restart_count"] == 0
            assert pending["deferred_reason"] == reason
            deferred.append(reason)

        # Now mark Bot idle (display_active=False, in_flight=0, quiet_seconds=300)
        _exec(f"echo '{idle_bot_json}' > /tmp/mock-bot-lifecycle.json")
        restarted_state: dict[str, Any] = {}
        for _ in range(30):
            restarted_state = json.loads(_exec("cat /tmp/yuki-snowluma-lifecycle.json").stdout)
            if (
                restarted_state.get("restart_count", 0) >= 1
                and restarted_state.get("status") == "running"
            ):
                break
            time.sleep(0.5)
        assert restarted_state.get("restart_count") == 1
        assert restarted_state.get("last_restart_reason") == "periodic"
        # Wait 3s more and confirm cooldown prevents immediate second restart
        time.sleep(3.0)
        cooldown_state = json.loads(_exec("cat /tmp/yuki-snowluma-lifecycle.json").stdout)
        assert cooldown_state.get("restart_count") == 1

        final_health = json.loads(
            _exec("python3 /usr/local/lib/yuki-snowluma/healthcheck.py --json").stdout
        )
        assert final_health["healthy"] is True
        evidence["watchdog"] = {
            "deferred_reason": deferred_state["deferred_reason"],
            "busy_or_unknown": deferred,
            "restart_count_after_idle": restarted_state["restart_count"],
            "last_restart_reason": restarted_state["last_restart_reason"],
            "cooldown_preserved": cooldown_state["restart_count"] == 1,
            "post_restart_healthy": final_health["healthy"],
        }
        # Only in the disposable container: inject a rejected start into the
        # real watchdog process. A failed command is not a completed restart.
        failure_state = json.loads(
            _exec(
                """set -eu
supervisorctl -c /etc/supervisord.conf stop yuki-lifecycle >/dev/null
mkdir /tmp/fault
cat > /tmp/fault/supervisorctl <<'EOF'
#!/bin/sh
case "$*" in *"start snowluma") exit 2 ;; esac
exit 0
EOF
chmod +x /tmp/fault/supervisorctl
PATH="/tmp/fault:$PATH" SNOWLUMA_RESTART_INTERVAL_HOURS=0.0001 \
    timeout 6s python3 /usr/local/lib/yuki-snowluma/lifecycle_watchdog.py || test "$?" -eq 124
cat /tmp/yuki-snowluma-lifecycle.json"""
            ).stdout
        )
        assert failure_state["restart_count"] == 0
        assert failure_state["last_restart_at"] is None
        assert failure_state["status"] == "restart_failed"
        evidence["restart_failure"] = failure_state["status"]
        _write_artifact("snowluma-real-container-e2e.json", evidence)
    finally:
        subprocess.run(["docker", "rm", "-f", container_name], capture_output=True, check=False)
        shutil.rmtree(work_dir, ignore_errors=True)
