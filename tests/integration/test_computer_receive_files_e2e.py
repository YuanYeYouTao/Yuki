"""E2E: a computer's owner lets one other Person put files on it.

Owner decision of 2026-12-25: access to a computer is its own grant, apart from the grant
of an agent on it. It reaches one fixed folder; taking files back out of that folder is in
``test_computer_fetch_files_e2e.py``.

Failure cases, written before the implementation:

C1  Publishing: someone else than the computer's Person can grant or revoke it; an unknown
    or disabled Person is granted; replaying a ``request_id`` or granting the same again
    creates a second grant; a replay for someone else returns the original.
C2  Coupling: a grant of an agent opens the computer; a grant of the computer opens an
    agent; revoking one ends the other.
C3  Receiving: bytes differ, the returned path is not where the file is, or the file is
    outside ``~/Yuki-Received``.
C4  Boundary: directories, ``..``, ``~`` or an absolute path in ``destination`` reach the
    disk, or the computer itself accepts such a name from the server.
C5  A second file of the same name replaces the first.
C6  Nothing else: the grant ID reads a file elsewhere, runs a command or drives the screen; the
    owner's device ID works for the grantee.
C7  Repeating one call writes again instead of returning its receipt, or a call cut off
    halfway cannot be finished by repeating it.
C8  Revocation: a new copy starts, a running one finishes, the refusal does not say why,
    or the owner's own copies stop.
C9  The owner's switch on the computer is off and files still arrive.
C10 The computer is offline: the call claims success, or says the grant is missing.
C11 A connector without this ability gets any part of the file (an older one would write
    it into its own working folder), or the refusal does not say what to update.
C12 Someone else, also in the same group, uses the grant; a merged Person loses it.
C13 Catalog: the grantee does not see the computer, sees the owner's device ID, or cannot
    tell which granted agent runs on it; the owner sees their own computer as shared.
C14 Contract: a revision that does not tell the endpoints are there.
C15 Cost: the grantee's computers or a computer's grants are found by a table scan.

Boundary: the real Connector package over TLS WSS, real Client API and Desktop
credentials, SQLite. No model, no paid call, a temporary home folder.

Artifact: ``test-results/computer-receive-files-e2e.json`` (states, codes and booleans).
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event, update
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_file_copy_e2e import direct_tools
from tests.integration.test_local_device_transport import actual_connector
from tests.integration.test_shared_local_agent_e2e import (
    Desktop,
    Peer,
    _conversation,
    _pair_desktop,
    _person,
    _problem,
    _start,
    _work,
)
from tests.support.person_merge import merge_persons
from tests.support.workspace_snapshots import snapshot_bytes
from yuki_agent_connector.drivers import DriverError

from yuki.client_api.http import ClientApi, attach_client_api
from yuki.client_api.http_errors import install_identity_errors
from yuki.client_api.version import CLIENT_API_REVISION
from yuki.client_api.works import ClientWorks
from yuki.identity.db_models import CanonicalPersonModel
from yuki.sandbox.client import SandboxClient
from yuki.services.image_preprocessor import ImagePreprocessor
from yuki.workspace.inspect import WorkspaceInspector
from yuki.workspace.service import WorkspaceService
from yuki.workspace.store import WorkspaceError

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "computer-receive-files-e2e.json"
RESULTS: dict[str, Any] = {}
ACCESS = "/client/v1/computer-access"
DATA = random.Random(20261225).randbytes(200_001)


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


class Scene:
    """A owns the computer, B is granted it, C never is."""

    def __init__(self, bridge, home: Path) -> None:
        self.bridge, self.home = bridge, home
        self.received = home / "Yuki-Received"
        self.count = 0

    async def open(self, tmp_path: Path) -> Scene:
        bridge = self.bridge
        self.people = {
            "A": bridge.env.person,
            "B": await _person(bridge, "10002", "20001", private=True),
            "C": await _person(bridge, "10003", "20001", private=True),
        }
        self.users = {"A": "10001", "B": "10002", "C": "10003"}
        self.entries = {
            "A": await _conversation(bridge, "inbound"),
            "B": await _conversation(bridge, "inbound-10002-private"),
            "C": await _conversation(bridge, "inbound-10003-private"),
        }
        app = FastAPI()
        install_identity_errors(app)
        works = ClientWorks(bridge.chat, {}, external_agents=bridge.service)
        attach_client_api(app, lambda: ClientApi(identity=bridge.chat, works=works))
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://desktop"
        )
        self.desk = Desktop(self.http)
        self.headers = {
            "A": {"Authorization": f"Bearer {bridge.chat_device['token']}"},
            "B": {"Authorization": f"Bearer {await _pair_desktop(bridge, self.people['B'])}"},
            "C": {"Authorization": f"Bearer {await _pair_desktop(bridge, self.people['C'])}"},
        }
        client = SandboxClient(tmp_path / "unused-sandbox")
        client.local_devices = bridge.service.local_devices
        self.store = bridge.env.store
        self.workspace = WorkspaceService(
            self.store,
            sandbox=client,
            visual_inspector=WorkspaceInspector(self.store, ImagePreprocessor()),
            conversation_media=None,
        )
        self.device = bridge.device["device_id"]
        return self

    def body(self, grantee: str, request: str | None = None, **changes: Any) -> dict[str, Any]:
        return {
            "request_id": request or str(uuid4()),
            "device_id": self.device,
            "grantee_person_id": grantee,
            "label": "工作电脑",
            "access": "receive_files",
            **changes,
        }

    async def grant(self, who: str = "B", by: str = "A", **changes: Any) -> httpx.Response:
        return await self.desk.post(
            ACCESS, json=self.body(self.people[who], **changes), headers=self.headers[by]
        )

    async def revoke(self, identity: str, by: str = "A") -> httpx.Response:
        return await self.desk.post(
            f"{ACCESS}/{identity}/revoke",
            json={"request_id": str(uuid4())},
            headers=self.headers[by],
        )

    async def overview(self, who: str) -> dict[str, Any]:
        return (await self.desk.get(ACCESS, headers=self.headers[who])).json()["data"]

    def artifact(self, name: str, data: bytes = DATA) -> str:
        return str(snapshot_bytes(self.store, name, data)["artifact_id"])

    async def copy(
        self, who: str, computer: str, destination: str, *, key: str | None = None, **source: Any
    ) -> dict[str, Any]:
        """``copy_file`` as the model calls it, for one Person."""
        self.count += 1
        call = direct_tools(self.bridge, self.workspace, self.people[who], self.users[who])
        source = source or {"artifact_id": self.artifact("报告.zip")}
        return await call(
            {**source, "destination": destination, "to_device": computer},
            key or f"receive-{self.count}",
        )

    def files(self) -> list[str]:
        """Everything on the computer's home, relative to it."""
        return sorted(
            path.relative_to(self.home).as_posix()
            for path in self.home.rglob("*")
            if path.is_file()
        )

    async def catalog(self, who: str) -> dict[str, Any]:
        async with _work(self.bridge, self.people[who], self.entries[who]) as control:
            view = await control.tool_outcome("get_tasks", {"agents": {}}, f"agents-{uuid4()}")
        assert view.ok, view
        return view.data


def _bytes(path: Path) -> bytes:
    return path.read_bytes()


@pytest.fixture
async def scene(bridge, tmp_path, monkeypatch):
    home = tmp_path / "owner-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    opened = await Scene(bridge, home).open(tmp_path)
    try:
        yield opened
    finally:
        await opened.http.aclose()


async def test_only_the_owner_grants_and_revokes(scene):
    """C1, C14."""
    from yuki.client_api.openapi import client_openapi

    request = str(uuid4())
    before = await scene.overview("A")
    granted = await scene.grant(request=request)
    grant = granted.json()["data"]
    replay = await scene.grant(request=request)
    again = await scene.grant()
    other = await scene.grant("C", request=request)
    disabled = await _person(scene.bridge, "10006", "20001")
    async with scene.bridge.database.immediate_session() as session:
        await session.execute(
            update(CanonicalPersonModel)
            .where(CanonicalPersonModel.id == disabled)
            .values(enabled=False)
        )

    async def raw(by: str = "A", **changes: Any) -> httpx.Response:
        return await scene.desk.post(
            ACCESS, json={**scene.body(scene.people["C"]), **changes}, headers=scene.headers[by]
        )

    chat_device = scene.bridge.chat_device["device_id"]
    contract = client_openapi()
    facts = RESULTS["C1_C14"] = {
        "computers": [set(item) == {"id", "label"} for item in before["computers"]],
        "candidates_have_b_and_c": {scene.people["B"], scene.people["C"]}
        <= {item["person_id"] for item in before["candidates"]},
        "state": grant["state"],
        "keys": sorted(grant),
        "replay_same": replay.json()["data"]["id"] == grant["id"],
        "again_same": again.json()["data"]["id"] == grant["id"],
        "replay_for_other": _problem(other),
        "by_the_grantee": _problem(await raw("B")),
        "a_chat_device": _problem(await raw(device_id=chat_device)),
        "unknown_person": _problem(await raw(grantee_person_id=str(uuid4()))),
        "disabled_person": _problem(await raw(grantee_person_id=disabled)),
        "themselves": _problem(await raw(grantee_person_id=scene.people["A"])),
        "unknown_level": (await raw(access="everything")).status_code,
        "revoked_by_the_grantee": _problem(await scene.revoke(grant["id"], "B")),
        "owner_lists": [
            item["id"] == grant["id"] for item in (await scene.overview("A"))["published"]
        ],
        "grantee_lists": [sorted(item) for item in (await scene.overview("B"))["received"]],
        "grantee_sees_computers": (await scene.overview("B"))["computers"],
        "revision": contract["info"]["x-yuki-api-revision"],
    }
    assert facts == {
        "computers": [True],
        "candidates_have_b_and_c": True,
        "state": "active",
        "keys": [
            "access",
            "created_at",
            "device",
            "grantee",
            "id",
            "label",
            "revoked_at",
            "state",
        ],
        "replay_same": True,
        "again_same": True,
        "replay_for_other": "idempotency_conflict",
        "by_the_grantee": "not_found",
        "a_chat_device": "not_found",
        "unknown_person": "not_found",
        "disabled_person": "not_found",
        "themselves": "validation_error",
        "unknown_level": 422,
        "revoked_by_the_grantee": "not_found",
        "owner_lists": [True],
        "grantee_lists": [
            ["access", "created_at", "id", "label", "provider", "revoked_at", "state"]
        ],
        "grantee_sees_computers": [],
        "revision": CLIENT_API_REVISION,
    }


async def test_files_arrive_in_the_one_folder_and_only_there(scene, tmp_path, monkeypatch):
    """C3, C4, C5, C7."""
    grant = (await scene.grant()).json()["data"]["id"]
    async with actual_connector(scene.bridge, tmp_path, monkeypatch) as connector:
        first = await scene.copy("B", grant, "报告.zip", key="first")
        after_first = scene.files()
        replayed = await scene.copy("B", grant, "报告.zip", key="first")
        after_replay = scene.files()
        second = await scene.copy("B", grant, "报告.zip")

        # Cut off after its first part, then the original call is taken up again.
        devices = scene.bridge.service.local_devices
        send = devices.file_request

        async def cut(device, actor, action, arguments, **kwargs):
            if arguments.get("offset"):
                raise WorkspaceError("device_offline")
            return await send(device, actor, action, arguments, **kwargs)

        monkeypatch.setattr(devices, "file_request", cut)
        half = await scene.copy("B", grant, "半截.zip", key="cut")
        monkeypatch.setattr(devices, "file_request", send)
        half_files = [Path(path).name for path in scene.files() if "半截" in path]
        whole = await scene.copy("B", grant, "半截.zip", key="cut")
        names = {}
        for destination in (
            "/etc/passwd",
            "../../.ssh/authorized_keys",
            "~/.zshrc",
            "a/b/c.txt",
            "C:\\Users\\me\\run.bat",
        ):
            result = await scene.copy("B", grant, destination)
            names[destination] = Path(result["path"]).name if not result["error"] else None
        nameless = await scene.copy("B", grant, "folder/..")
        everything = scene.files()

        # The computer keeps the boundary itself, whatever the server sends.
        refused = {}
        for name in ("../up.txt", "/abs.txt", "a/b.txt", "a\\b.txt", "..", ".", "", "x\0y"):
            with pytest.raises(DriverError) as error:
                await connector.files.execute(
                    {
                        "id": f"raw:{name}",
                        "resource": "file",
                        "action": "receive",
                        "arguments": {
                            "transfer_id": f"raw:{name!r}",
                            "path": name,
                            "size": 0,
                            "sha256": hashlib.sha256(b"").hexdigest(),
                            "offset": 0,
                            "data_base64": "",
                            "final": True,
                        },
                    }
                )
            refused[repr(name)] = error.value.code
        after_raw = scene.files()
    target = Path(first["path"])
    arrived, later = _bytes(target), _bytes(Path(second["path"]))
    facts = RESULTS["C3_C4_C5_C7"] = {
        "status": first["status"],
        "bytes": arrived == DATA,
        "sha256": first["sha256"] == hashlib.sha256(DATA).hexdigest(),
        "folder": target.parent.parent == scene.received,
        "folder_mode": oct(scene.received.stat().st_mode & 0o777),
        "files_after_first": len(after_first),
        "replay_same_path": replayed["path"] == first["path"],
        "replay_writes_nothing": after_replay == after_first,
        "same_name_kept_apart": second["path"] != first["path"] and arrived == later,
        "cut_off": [half["error"], half_files],
        "taken_up_again": [whole["status"], _bytes(Path(whole["path"])) == DATA],
        "names": names,
        "nameless": nameless["error"],
        "all_inside": all(path.startswith("Yuki-Received/") for path in everything),
        "refused_by_the_computer": sorted(set(refused.values())),
        "raw_wrote_nothing": after_raw == everything,
    }
    assert facts == {
        "status": "succeeded",
        "bytes": True,
        "sha256": True,
        "folder": True,
        "folder_mode": "0o700",
        "files_after_first": 1,
        "replay_same_path": True,
        "replay_writes_nothing": True,
        "same_name_kept_apart": True,
        "cut_off": ["device_offline", []],
        "taken_up_again": ["succeeded", True],
        "names": {
            "/etc/passwd": "passwd",
            "../../.ssh/authorized_keys": "authorized_keys",
            "~/.zshrc": ".zshrc",
            "a/b/c.txt": "c.txt",
            "C:\\Users\\me\\run.bat": "run.bat",
        },
        "nameless": "invalid_file_name",
        "all_inside": True,
        "refused_by_the_computer": ["invalid_file_name"],
        "raw_wrote_nothing": True,
    }


async def test_the_grant_opens_nothing_else(scene, tmp_path, monkeypatch):
    """C6, C12."""
    grant = (await scene.grant()).json()["data"]["id"]
    secret = scene.home / "secret.txt"
    secret.write_text("private")
    async with actual_connector(scene.bridge, tmp_path, monkeypatch):
        devices = scene.bridge.service.local_devices
        source = {"actor_person_id": scene.people["B"]}
        client = scene.workspace.sandbox

        async def refusal(awaitable) -> str:
            try:
                result = await awaitable
            except Exception as error:
                return str(getattr(error, "code", None) or error)
            return str(result.get("error"))

        read = {}
        for name, device in (("grant", grant), ("device", scene.device)):
            read[name] = {
                "copy": (await _read(scene, device, secret, grant))["error"],
                "stat": await refusal(
                    devices.file_request(
                        device, scene.people["B"], "stat", {"path": str(secret)}, identity="s"
                    )
                ),
                "write": await refusal(
                    devices.file_request(
                        device,
                        scene.people["B"],
                        "write",
                        {"transfer_id": "w", "path": str(scene.home / "planted")},
                        identity="w",
                    )
                ),
                "command": await refusal(
                    client.execute(
                        "terminal_exec",
                        {"device_id": device, "command": "id", "cwd": str(scene.home)},
                        request_id=f"exec-{name}",
                        source={**source, "conversation_id": scene.entries["B"][0]},
                    )
                ),
                "screen": await refusal(
                    devices.screen_action(
                        "computer",
                        {"device": device, "action": "screenshot"},
                        request_id=f"screen-{name}",
                        source=source,
                        max_dimension=100,
                        max_pixels=10_000,
                    )
                ),
            }
        by_c = await scene.copy("C", grant, "报告.zip")
        owner_id = await scene.copy("B", scene.device, "报告.zip")
        left = scene.files()
    facts = RESULTS["C6_C12"] = {
        "read_and_run": read,
        "someone_else": by_c["error"],
        "with_the_owner_device_id": owner_id["error"],
        "files": left,
    }
    assert set(facts["read_and_run"]) == {"grant", "device"}
    # The grant reads its one folder (test_computer_fetch_files_e2e), never a file elsewhere.
    copies = {name: results.pop("copy") for name, results in facts["read_and_run"].items()}
    assert copies == {"grant": "outside_received_folder", "device": "device_not_found"}
    for results in facts["read_and_run"].values():
        assert set(results.values()) <= {"not_found", "unauthenticated"}, results
    assert facts["someone_else"] == facts["with_the_owner_device_id"] == "device_not_found"
    assert facts["files"] == ["secret.txt"]


async def _read(scene: Scene, device: str, path: Path, to: str) -> dict[str, Any]:
    call = direct_tools(scene.bridge, scene.workspace, scene.people["B"], "10002")
    return await call(
        {"path": str(path), "device": device, "destination": "stolen.txt", "to_device": to},
        f"read-{uuid4()}",
    )


async def test_revocation_the_owner_switch_and_offline(scene, tmp_path, monkeypatch):
    """C8, C9, C10."""
    grant = (await scene.grant()).json()["data"]["id"]
    offline = await scene.copy("B", grant, "报告.zip", key="offline")
    async with actual_connector(scene.bridge, tmp_path, monkeypatch) as connector:
        # The owner's own switch comes first (the connector's configuration on disk).
        switched_on = connector.config
        connector.config = replace(switched_on, full_access=False)
        closed = await scene.copy("B", grant, "报告.zip")
        connector.config = switched_on
        after_closed = scene.files()

        # Revoked while the file is on its way: the next part is not sent.
        devices = scene.bridge.service.local_devices
        sent = devices.file_request
        parts: list[int] = []

        async def revoke_after_first(device, actor, action, arguments, **kwargs):
            result = await sent(device, actor, action, arguments, **kwargs)
            if action == "receive":
                parts.append(arguments["offset"])
                if len(parts) == 1:
                    revoked = await scene.revoke(grant)
                    assert revoked.json()["data"]["state"] == "revoked"
            return result

        monkeypatch.setattr(devices, "file_request", revoke_after_first)
        running = await scene.copy("B", grant, "报告.zip")
        monkeypatch.setattr(devices, "file_request", sent)
        new = await scene.copy("B", grant, "报告.zip")
        own = await scene.copy("A", scene.device, str(scene.home / "own.zip"))
        finished = [path for path in scene.files() if not path.endswith(".part")]
        regrant = (await scene.grant()).json()["data"]
        again = await scene.copy("B", regrant["id"], "报告.zip")
    facts = RESULTS["C8_C9_C10"] = {
        "offline": [offline["error"], offline["uncertain"]],
        "switch_off": closed["error"],
        "switch_off_message": closed["message"],
        "switch_off_files": after_closed,
        "parts_after_revocation": len(parts) - 1,
        "running": running["error"],
        "new": new["error"],
        "new_message": new["message"],
        "owner_still_copies": own["status"],
        "complete_files": finished,
        "granted_again": [regrant["id"] != grant, again["status"]],
    }
    assert facts == {
        "offline": ["device_offline", False],
        "switch_off": "full_access_disabled",
        "switch_off_message": "这台电脑的主人关掉了 Yuki 的访问，本次没有读写文件",
        "switch_off_files": [],
        "parts_after_revocation": 0,
        "running": "computer_access_revoked",
        "new": "computer_access_revoked",
        "new_message": "电脑主人已撤销传文件的授权，本次没有传完，不要重试",
        "owner_still_copies": "succeeded",
        "complete_files": ["own.zip"],
        "granted_again": [True, "succeeded"],
    }


async def test_a_connector_without_this_ability_gets_nothing(scene):
    """C11: the protocol double declares no abilities, as every connector before 0.10.12."""
    grant = (await scene.grant()).json()["data"]["id"]
    old = await Peer(scene.bridge, scene.bridge.device["token"], [{"id": "a-codex"}]).start()
    try:
        result = await scene.copy("B", grant, "报告.zip")
        commands = [c["action"] for c in old.commands if c.get("resource") == "file"]
    finally:
        await old.close()
    facts = RESULTS["C11"] = {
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


async def test_agent_and_computer_grants_do_not_touch_each_other(scene):
    """C2, C13."""
    box = await Peer(
        scene.bridge, scene.bridge.device["token"], [{"id": "a-codex"}, {"id": "a-second"}]
    ).start()
    try:
        shares = await scene.desk.get("/client/v1/agent-shares", headers=scene.headers["A"])
        [first, _] = shares.json()["data"]["instances"]

        async def share(who: str) -> str:
            response = await scene.desk.post(
                "/client/v1/agent-shares",
                json={
                    "request_id": str(uuid4()),
                    "instance_id": first["instance_id"],
                    "grantee_person_id": scene.people[who],
                    "label": "Codex",
                },
                headers=scene.headers["A"],
            )
            return str(response.json()["data"]["id"])

        agent = await share("B")
        agent_only = {
            "computers": (await scene.catalog("B")).get("shared_computers"),
            "copy_with_agent_grant": (await scene.copy("B", agent, "报告.zip"))["error"],
        }
        computer = (await scene.grant()).json()["data"]["id"]
        to_c = (await scene.grant("C")).json()["data"]["id"]
        catalog = await scene.catalog("B")
        async with _work(scene.bridge, scene.people["C"], scene.entries["C"]) as control:
            as_agent = await _start(control, "computer-as-agent", to_c)
            as_instance = await _start(control, "owner-instance", first["instance_id"])
        c_catalog = await scene.catalog("C")
        a_catalog = await scene.catalog("A")
        # Ending one leaves the other as it was.
        await scene.desk.post(
            f"/client/v1/agent-shares/{agent}/revoke",
            json={"request_id": str(uuid4())},
            headers=scene.headers["A"],
        )
        after_agent = await scene.catalog("B")
        second = await share("B")
        await scene.revoke(computer)
        after_computer = await scene.catalog("B")
    finally:
        await box.close()
    [entry] = catalog["shared_computers"]
    facts = RESULTS["C2_C13"] = {
        "agent_only": agent_only,
        "keys": sorted(entry),
        "is_the_grant": entry["device"] == computer,
        "allowed": entry["allowed"],
        "state": [entry["state"], entry["online"]],
        "agents": entry["agents"] == [agent],
        "owner_device_shown": scene.device
        in json.dumps(
            [catalog["shared_computers"], catalog["shared"], catalog["devices"]], ensure_ascii=False
        ),
        "computer_as_agent": as_agent.error_code,
        "owner_instance": as_instance.error_code,
        "without_an_agent": [item["agents"] for item in c_catalog["shared_computers"]],
        "owner_sees_shared": a_catalog["shared_computers"],
        "after_agent_revoked": [
            [item["state"] for item in after_agent["shared"]],
            [[item["state"], item["agents"]] for item in after_agent["shared_computers"]],
        ],
        "after_computer_revoked": [
            [item["agent"] == second for item in after_computer["shared"]],
            after_computer["shared_computers"],
        ],
    }
    assert facts == {
        "agent_only": {"computers": [], "copy_with_agent_grant": "device_not_found"},
        "keys": ["agents", "allowed", "device", "online", "provider", "shared_name", "state"],
        "is_the_grant": True,
        "allowed": ["receive_files", "fetch_files"],
        "state": ["active", True],
        "agents": True,
        "owner_device_shown": False,
        "computer_as_agent": "external_agent_not_found",
        "owner_instance": "external_agent_not_found",
        "without_an_agent": [[]],
        "owner_sees_shared": [],
        "after_agent_revoked": [[], [["active", []]]],
        "after_computer_revoked": [[True], []],
    }


async def test_removed_computer_merged_person_and_cost(scene, tmp_path, monkeypatch):
    """C12, C15, and the state of a computer that is gone."""
    from yuki.external_agents.computer_sharing import held_by

    merged = await _person(scene.bridge, "10005", "20001")
    response = await scene.desk.post(ACCESS, json=scene.body(merged), headers=scene.headers["A"])
    grant = response.json()["data"]["id"]
    async with scene.bridge.database.immediate_session() as session:
        await merge_persons(session, merged, scene.people["B"])
    async with actual_connector(scene.bridge, tmp_path, monkeypatch):
        after_merge = await scene.copy("B", grant, "报告.zip")

    statements: list[str] = []

    def count(_conn, _cursor, statement, *_rest):
        statements.append(statement)

    async def queries(who: str) -> int:
        statements.clear()
        await scene.catalog(who)
        return len(statements)

    engine = scene.bridge.database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        none = await queries("C")
        one = await queries("B")
    finally:
        event.remove(engine, "before_cursor_execute", count)
    async with scene.bridge.database.read_session() as reader:
        compiled = held_by(scene.people["B"]).compile(
            engine, compile_kwargs={"literal_binds": True}
        )
        plan = " ".join(
            str(row[3])
            for row in await (await reader.connection()).exec_driver_sql(
                f"EXPLAIN QUERY PLAN {compiled}"
            )
        )

    removed = await scene.desk.delete(
        f"/client/v1/devices/{scene.device}", headers=scene.headers["A"]
    )
    gone = await scene.copy("B", grant, "报告.zip")
    assert one - none <= 4, "one more computer costs a few reads, never a scan"
    facts = RESULTS["C12_C15"] = {
        "merged_person": after_merge["status"],
        "by_index": "ix_client_device_grants_grantee" in plan
        and "SCAN client_device_grants" not in plan,
        "computer_removed": removed.status_code,
        "state": (await scene.overview("A"))["published"][0]["state"],
        "use": gone["error"],
    }
    assert facts == {
        "merged_person": "succeeded",
        "by_index": True,
        "computer_removed": 200,
        "state": "device_revoked",
        "use": "computer_access_device_revoked",
    }
