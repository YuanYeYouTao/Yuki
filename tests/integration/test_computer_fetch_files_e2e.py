"""E2E: a computer's owner lets one other Person take files back out of ``Yuki-Received``.

Owner decision of 2026-12-26: a person may ask an agent on someone else's computer for a
picture, but the finished file stayed there. Taking files back is its own ability, granted
and revoked apart from sending files and from the agents, and reaches that one folder only.

Failure cases, written before the implementation:

F1  Coupling: a grant to send files, or a grant of an agent, reads a file; a grant to take
    files sends one, runs a command or drives the screen; revoking one ability ends the other.
F2  Place: an absolute path elsewhere, ``..``, ``~``, a folder whose name only begins the
    same, or a link inside the folder that leads outside is read, by the server's command or
    by the computer itself; the refusal tells whether the file outside exists.
F3  Paths an agent reports are refused: absolute, from ``~``, relative to the folder, in a
    subfolder, or when the folder itself is a link to another disk.
F4  The bytes that arrive differ, or the picture cannot be looked at before it is sent on.
F5  Revocation: the next part still comes, the cut-off copy appears in Yuki's environment,
    or the computer keeps the file open.
F6  The owner's switch is off, or the computer is offline, and the copy claims success or
    blames a missing grant.
F7  A connector without this ability gets a command, above all the ordinary read that opens
    any path of the computer.
F8  Someone else uses the grant, or the owner's device ID works for the grantee.
F9  Catalog: one computer with two abilities looks like two computers, an ID works for one
    ability only, or the owner's device ID is shown.
F10 Contract: the ability cannot be granted over the client API, a second ability returns
    the first grant, or the revision is not raised.
F11 A missing file is reported as a missing computer or a missing grant.
F12 Reading and taking split up (owner decision): the one grant cannot look at a picture or
    send it straight to the chat, or a grant to send files can; a refused send reaches the
    chat, or tells the model to check its arguments instead of what was refused.

Artifact: ``test-results/computer-fetch-files-e2e.json`` (states, codes and booleans).
"""

from __future__ import annotations

import json
import os
import random
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.integration.test_computer_receive_files_e2e import Scene
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_file_copy_e2e import direct_tools, manager_socket, png_bytes
from tests.integration.test_local_device_transport import actual_connector
from tests.integration.test_shared_local_agent_e2e import Peer
from yuki_agent_connector.drivers import DriverError

from yuki.sandbox.client import SandboxClient
from yuki.services.image_preprocessor import ImagePreprocessor
from yuki.workspace.inspect import WorkspaceInspector
from yuki.workspace.service import WorkspaceService

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Manager safe FDs require POSIX")

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "computer-fetch-files-e2e.json"
RESULTS: dict[str, Any] = {}
PICTURE = png_bytes()
LARGE = random.Random(20261226).randbytes(200_001)


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


class FetchScene(Scene):
    """The same three people, with a real environment for Yuki to copy into."""

    environment: Path

    def connect(self, socket: Path, environment: Path) -> FetchScene:
        client = SandboxClient(socket)
        client.local_devices = self.bridge.service.local_devices
        self.environment = environment
        self.workspace = WorkspaceService(
            self.store,
            sandbox=client,
            visual_inspector=WorkspaceInspector(self.store, ImagePreprocessor()),
            conversation_media=None,
        )
        return self

    async def allow(self, access: str = "fetch_files", who: str = "B") -> str:
        return str((await self.grant(who, access=access)).json()["data"]["id"])

    def put(self, name: str, data: bytes = PICTURE) -> Path:
        """What an agent on the computer leaves there."""
        path = self.received / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    async def fetch(
        self, who: str, computer: str, path: str | Path, destination: str | None = None
    ) -> dict[str, Any]:
        """``copy_file`` out of a computer as the model calls it, for one Person."""
        self.count += 1
        call = direct_tools(self.bridge, self.workspace, self.people[who], self.users[who])
        return await call(
            {
                "path": str(path),
                "device": computer,
                "destination": destination or f"fetched-{self.count}",
            },
            f"fetch-{self.count}",
        )

    async def view(self, who: str, computer: str, path: str | Path) -> dict[str, Any]:
        self.count += 1
        return await self.call(who, "view_file", {"path": str(path), "device": computer})

    async def send(self, who: str, computer: str, path: str | Path) -> dict[str, Any]:
        """``send`` straight from a computer into this Person's own chat."""
        self.count += 1
        file = {"path": str(path), "device": computer}
        conversation, event = self.entries[who]
        return await self.call(
            who,
            "send",
            {"file": file},
            conversation_id=conversation,
            source_event_id=event,
            presence_id=self.bridge.env.presence,
        )

    async def call(self, who: str, tool: str, arguments: dict[str, Any], **chat: Any):
        call = direct_tools(
            self.bridge, self.workspace, self.people[who], self.users[who], tool=tool, **chat
        )
        return await call(arguments, f"{tool}-{self.count}")

    @staticmethod
    def left_open(connector: Any) -> int:
        return sum(task.exception() is None for task in connector.files.sources.values())

    def arrived(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.environment).as_posix(): path.read_bytes()
            for path in self.environment.rglob("*")
            if path.is_file()
        }


@pytest.fixture
async def scene(bridge, tmp_path, monkeypatch):
    home = tmp_path / "owner-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    opened = FetchScene(bridge, home)
    await opened.open(tmp_path)
    try:
        async with manager_socket(tmp_path, opened.store, tmp_path / "cache") as (manager, socket):
            yield opened.connect(socket, manager.files.root)
    finally:
        await opened.http.aclose()


async def test_the_finished_picture_comes_back(scene, tmp_path, monkeypatch):
    """F3, F4, F9, F11: sent over, changed there, looked at and taken back."""
    sending = await scene.allow("receive_files")
    await scene.allow()
    [computer] = (await scene.catalog("B"))["shared_computers"]
    async with actual_connector(scene.bridge, tmp_path, monkeypatch) as connector:
        original = scene.artifact("原图.png", PICTURE)
        sent = await scene.copy("B", computer["device"], "原图.png", artifact_id=original)
        # The agent saves its result next to the picture it was given.
        beside = Path(sent["path"]).with_name("成图.png")
        beside.write_bytes(PICTURE + b"edited")
        scene.put("large.bin", LARGE)
        by_path = {
            "absolute": await scene.fetch("B", computer["device"], beside, "成图.png"),
            "home": await scene.fetch("B", computer["device"], "~/Yuki-Received/large.bin"),
            "relative": await scene.fetch("B", computer["device"], "large.bin"),
            "subfolder": await scene.fetch(
                "B", computer["device"], beside.relative_to(scene.received)
            ),
        }
        arrived = scene.arrived()
        viewed = await scene.workspace.execute(
            "view_file",
            {"path": sent["path"], "device": computer["device"]},
            request_id="view-original",
            source={"actor_person_id": scene.people["B"]},
        )
        missing = await scene.fetch("B", computer["device"], "没有这个.png")
        # The owner keeps the folder on another disk.
        moved = tmp_path / "other-disk"
        scene.received.rename(moved)
        scene.received.symlink_to(moved)
        linked = await scene.fetch("B", computer["device"], scene.received / "large.bin")
        left_open = scene.left_open(connector)
    facts = RESULTS["F3_F4_F9_F11"] = {
        "one_computer": computer["device"] == sending,
        "allowed": computer["allowed"],
        "errors": {name: result["error"] for name, result in by_path.items()},
        "picture": arrived["成图.png"] == PICTURE + b"edited",
        "large": [data == LARGE for name, data in arrived.items() if "fetched" in name].count(True),
        "viewed_images": len(viewed.images),
        "missing": missing["error"],
        "folder_is_a_link": linked["error"],
        "left_open": left_open,
    }
    assert facts == {
        "one_computer": True,
        "allowed": ["receive_files", "fetch_files"],
        "errors": dict.fromkeys(by_path),
        "picture": True,
        "large": 2,
        "viewed_images": 1,
        "missing": "file_open_failed",
        "folder_is_a_link": None,
        "left_open": 0,
    }


async def test_nothing_outside_the_folder_is_read(scene, tmp_path, monkeypatch):
    """F2."""
    grant = await scene.allow()
    secret = scene.home / "secret.txt"
    secret.write_text("private")
    scene.put("ok.png")
    sibling = scene.home / "Yuki-Received-old" / "old.txt"
    sibling.parent.mkdir()
    sibling.write_text("private")
    (scene.received / "link.txt").symlink_to(secret)
    (scene.received / "up").symlink_to(scene.home)
    paths = [
        str(secret),
        str(scene.home / "no-such-file.txt"),
        "~/secret.txt",
        "../secret.txt",
        "~/Yuki-Received/../secret.txt",
        str(sibling),
        "link.txt",
        "up/secret.txt",
        "/etc/hosts",
    ]
    async with actual_connector(scene.bridge, tmp_path, monkeypatch) as connector:
        refused = {path: (await scene.fetch("B", grant, path))["error"] for path in paths}
        # The computer keeps the boundary itself, whatever the server sends.
        raw = set()
        for index, path in enumerate(paths):
            with pytest.raises(DriverError) as error:
                await connector.files.execute(
                    {
                        "id": f"raw-{index}",
                        "resource": "file",
                        "action": "fetch",
                        "arguments": {"path": path},
                    }
                )
            raw.add(error.value.code)
    facts = RESULTS["F2"] = {
        "refused": sorted(set(refused.values())),
        "by_the_computer": sorted(raw),
        "arrived": sorted(scene.arrived()),
    }
    assert facts == {
        "refused": ["outside_received_folder"],
        "by_the_computer": ["outside_received_folder"],
        "arrived": [],
    }


async def test_each_ability_is_its_own_grant(scene, tmp_path, monkeypatch):
    """F1, F8, F9, F10."""
    from yuki.client_api.openapi import client_openapi

    scene.put("ok.png")
    sending, taking = await scene.allow("receive_files"), await scene.allow("fetch_files", "C")
    published = [item["access"] for item in (await scene.overview("A"))["published"]]
    source = {"actor_person_id": scene.people["C"]}
    async with actual_connector(scene.bridge, tmp_path, monkeypatch):
        devices = scene.bridge.service.local_devices

        async def refusal(awaitable) -> str:
            try:
                result = await awaitable
            except Exception as error:
                return str(getattr(error, "code", None) or error)
            return str(result.get("error"))

        only_sending = await scene.fetch("B", sending, "ok.png")
        only_taking = {
            "send": (await scene.copy("C", taking, "报告.zip"))["error"],
            "stat": await refusal(
                devices.file_request(
                    taking,
                    scene.people["C"],
                    "stat",
                    {"path": str(scene.received / "ok.png")},
                    identity="s",
                )
            ),
            "command": await refusal(
                scene.workspace.sandbox.execute(
                    "terminal_exec",
                    {"device_id": taking, "command": "id", "cwd": str(scene.home)},
                    request_id="exec",
                    source={**source, "conversation_id": scene.entries["C"][0]},
                )
            ),
            "screen": await refusal(
                devices.screen_action(
                    "computer",
                    {"device": taking, "action": "screenshot"},
                    request_id="screen",
                    source=source,
                    max_dimension=100,
                    max_pixels=10_000,
                )
            ),
        }
        by_someone_else = await scene.fetch("B", taking, "ok.png")
        owner_id = await scene.fetch("C", scene.device, "ok.png")
        # The second ability on the same computer: one entry, and either ID names it.
        second = await scene.allow("fetch_files")
        both = (await scene.catalog("B"))["shared_computers"]
        by_first_id = await scene.fetch("B", sending, "ok.png")
        by_second_id = await scene.copy("B", second, "报告.zip")
        await scene.revoke(sending)
        after = (await scene.catalog("B"))["shared_computers"]
        still_taking = await scene.fetch("B", sending, "ok.png")
        no_longer_sending = await scene.copy("B", second, "报告.zip")
    facts = RESULTS["F1_F8_F9_F10"] = {
        "published": sorted(published),
        "unknown_level": (await scene.grant(access="read_files")).status_code,
        "only_sending": [only_sending["error"], only_sending["message"]],
        "only_taking": only_taking,
        "someone_else": by_someone_else["error"],
        "owner_device_id": owner_id["error"],
        "both": [[item["device"] == sending, item["allowed"]] for item in both],
        "owner_device_shown": scene.device in json.dumps(both),
        "either_id": [by_first_id["error"], by_second_id["error"]],
        "after_one_revoked": [[item["device"] == second, item["allowed"]] for item in after],
        "still_taking": still_taking["error"],
        "no_longer_sending": no_longer_sending["error"],
        "revision": client_openapi()["info"]["x-yuki-api-revision"],
    }
    assert facts == {
        "published": ["fetch_files", "receive_files"],
        "unknown_level": 422,
        "only_sending": [
            "computer_access_not_granted",
            "电脑主人没有给这一项授权，本次没有传；allowed 列出了可以做的",
        ],
        "only_taking": {
            "send": "computer_access_not_granted",
            "stat": "unauthenticated",
            "command": "unauthenticated",
            "screen": "unauthenticated",
        },
        "someone_else": "device_not_found",
        "owner_device_id": "device_not_found",
        "both": [[True, ["receive_files", "fetch_files"]]],
        "owner_device_shown": False,
        "either_id": [None, None],
        "after_one_revoked": [[True, ["fetch_files"]]],
        "still_taking": None,
        "no_longer_sending": "computer_access_revoked",
        "revision": 21,
    }


async def test_one_grant_reads_and_takes(scene, tmp_path, monkeypatch):
    """F12: looked at and sent straight to the chat, or neither."""
    grant = await scene.allow()
    sending = await scene.allow("receive_files", "C")
    scene.put("成图.png")
    (scene.home / "secret.png").write_bytes(PICTURE)
    chat = scene.bridge.env.bot.calls
    async with actual_connector(scene.bridge, tmp_path, monkeypatch) as connector:
        seen = await scene.view("B", grant, "成图.png")
        sent = await scene.send("B", grant, "成图.png")
        delivered = len(chat)
        refused = {
            "view_outside": await scene.view("B", grant, "~/secret.png"),
            "view_with_sending": await scene.view("C", sending, "成图.png"),
            "send_outside": await scene.send("B", grant, "~/secret.png"),
            "send_with_sending": await scene.send("C", sending, "成图.png"),
        }
        left_open = scene.left_open(connector)
    facts = RESULTS["F12"] = {
        "seen": seen["error"],
        "sent": [sent["error"], sent.get("status")],
        "sent_picture": scene.store.read_bytes(sent["artifact_id"])[1] == PICTURE,
        "chat_messages": [delivered > 0, len(chat) - delivered],
        "refused": {name: result["error"] for name, result in refused.items()},
        "send_says_why": [
            refused[f"send_{case}"]["message"] == refused[f"view_{case}"]["message"]
            for case in ("outside", "with_sending")
        ],
        "left_open": left_open,
    }
    assert facts == {
        "seen": None,
        "sent": [None, "succeeded"],
        "sent_picture": True,
        "chat_messages": [True, 0],
        "refused": {
            "view_outside": "outside_received_folder",
            "view_with_sending": "computer_access_not_granted",
            "send_outside": "outside_received_folder",
            "send_with_sending": "computer_access_not_granted",
        },
        "send_says_why": [True, True],
        "left_open": 0,
    }


async def test_revocation_the_owner_switch_and_offline(scene, tmp_path, monkeypatch):
    """F5, F6."""
    grant = await scene.allow()
    scene.put("large.bin", LARGE)
    offline = await scene.fetch("B", grant, "large.bin")
    async with actual_connector(scene.bridge, tmp_path, monkeypatch) as connector:
        switched_on = connector.config
        connector.config = replace(switched_on, full_access=False)
        closed = await scene.fetch("B", grant, "large.bin")
        connector.config = switched_on

        devices = scene.bridge.service.local_devices
        sent = devices.file_request
        parts: list[int] = []

        async def revoke_after_first(device, actor, action, arguments, **kwargs):
            result = await sent(device, actor, action, arguments, **kwargs)
            if action == "read":
                parts.append(arguments["offset"])
                if len(parts) == 1:
                    revoked = await scene.revoke(grant)
                    assert revoked.json()["data"]["state"] == "revoked"
            return result

        monkeypatch.setattr(devices, "file_request", revoke_after_first)
        running = await scene.fetch("B", grant, "large.bin", "half.bin")
        monkeypatch.setattr(devices, "file_request", sent)
        new = await scene.fetch("B", grant, "large.bin")
        left_open = scene.left_open(connector)
    facts = RESULTS["F5_F6"] = {
        "offline": [offline["error"], offline["uncertain"]],
        "switch_off": closed["error"],
        "parts_after_revocation": len(parts) - 1,
        "running": running["error"],
        "new": [new["error"], new["message"]],
        "arrived": sorted(scene.arrived()),
        "left_open": left_open,
    }
    assert facts == {
        "offline": ["device_offline", False],
        "switch_off": "full_access_disabled",
        "parts_after_revocation": 0,
        "running": "computer_access_revoked",
        "new": [
            "computer_access_revoked",
            "电脑主人已撤销这项授权，本次没有传完，不要重试",
        ],
        "arrived": [],
        "left_open": 0,
    }


async def test_an_older_connector_gets_no_command(scene):
    """F7: 0.10.12 takes files in, and its ordinary read opens any path."""
    grant = await scene.allow()
    old = await Peer(scene.bridge, scene.bridge.device["token"], [{"id": "a-codex"}]).start()
    try:
        connection = scene.bridge.service.connections.get(scene.device)
        connection.device_capabilities = {"full_access": True, "receive_files": True}
        result = await scene.fetch("B", grant, "ok.png")
        commands = [c["action"] for c in old.commands if c.get("resource") == "file"]
    finally:
        await old.close()
    facts = RESULTS["F7"] = {
        "error": result["error"],
        "message": result["message"],
        "file_commands": commands,
    }
    assert facts == {
        "error": "connector_outdated",
        "message": "这台电脑的连接器版本过旧，还做不到这一项，本次没有传；"
        "请电脑主人在 Yuki 桌面端「設定 › 這台電腦」更新连接器",
        "file_commands": [],
    }
