"""Desktop installation authority, durable handoff and receipt reconciliation.

Failure cases written before implementation:
- The server publishes an offer for the wrong device or Person, accepts a forged device,
  or treats a deployment offered by a member as permission to update the server.
- A refresh with the same target invalidates the token, a changed build keeps it, or a
  later discovery expands an earlier selection. Duplicated entries can run an update twice.
- An obsolete/missing/unavailable item cancels a separate eligible item in the batch.
- A later, separate request for the same pending/running offer executes it again or loses
  the first operation's result instead of following that operation within the new batch.
- Replaying an admitted request starts over, mutates its scope, duplicates audit, or loses
  the original event. A pending operation survives host withdrawal or loss of authority.
- A second device claims or completes the install; racing claims both win. A lost reply
  or restart issues another claim. Marking an operation complete before claim is accepted.
- The verified result is replaced with a conflict, unknown is treated as success or forces
  another download, or a late verified result cannot be reconciled after catalog removal.
- A retired device can still run an update, or deleting it destroys the original receipt.
- Explicitly forgetting a Person leaves their installation history behind or erases a
  different Person's batch that referenced the same offer.
- An old schema cannot upgrade, re-upgrading erases receipts, or the API advertises a
  capability without the corresponding endpoints.

Artifacts: test-results/managed-updates/{handoff,authority,migration}.json.
"""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from sqlalchemy import select
from tests.support.manage_scene import ManageScene
from tests.support.person_forget import NO_NATIVE_TASKS

from yuki.admin.models import ControlAuditRef
from yuki.client_api.db_models import UpdateOperationModel, UpdateSelectionModel
from yuki.client_api.errors import ClientError
from yuki.client_api.http import attach_client_api
from yuki.client_api.openapi import client_openapi
from yuki.identity.db_models import CanonicalPersonModel
from yuki.persistence.models import AdminOperationEventModel, ChatEventModel
from yuki.persistence.people_repository import PeopleRepository

ROOT = Path("test-results/managed-updates")
BOT = dict(
    id="server",
    scope="deployment",
    label="Bot and Manager",
    current="4.2.0",
    available="4.2.1",
    reference="release-1",
    detail="local",
)
APP = dict(
    id="desktop",
    scope="device",
    label="Desktop",
    current="1.0",
    available="1.1",
    reference="build-B",
    detail="relaunch",
)
OTHER = dict(APP, id="other", label="Standalone", available=None, detail="manual")


def artifact(name, **facts):
    ROOT.mkdir(exist_ok=True, parents=True)
    (ROOT / f"{name}.json").write_text(
        json.dumps(facts, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
    )


async def pair(scene, person, name):
    identity = scene.app.client_identity
    code = await identity.issue_for_operator(person, str(uuid4()), str(uuid4()))
    paired = await identity.pair(code["code"], name)
    return {"Authorization": "Bearer " + paired["token"]}


def desktop(scene):
    app = FastAPI()
    attach_client_api(app, lambda: scene.app.client_api)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test/client/v1/"
    )


async def post(client, who, path, **body):
    response = await client.post("updates/" + path, headers=who, json=body)
    response.raise_for_status()
    return response.json()["data"]


async def submit(service, owner, request, *tokens, event=None):
    return await service.apply(
        owner,
        request,
        list(tokens),
        audit=ControlAuditRef(
            user_id="fixture",
            principal_kind="person",
            principal_id=owner,
            trigger_event_id=event,
            control_request_id=request,
        ),
    )


async def test_handoff_and_recovery(database, tmp_path):
    from yuki.client_api.updates import ManagedUpdates

    service = ManagedUpdates(database)
    async with ManageScene(database, tmp_path) as scene, desktop(scene) as client:
        owner = scene.owner
        host = await pair(scene, owner, "Laptop")
        second = await pair(scene, owner, "Other")
        outsider = await pair(scene, scene.member, "Elsewhere")
        meta = (await client.get("meta")).json()["data"]
        assert "managed_updates" in meta["capabilities"]
        assert "message_receipts" in meta["capabilities"]
        assert meta["api_revision"] >= 22
        routes = client_openapi()["paths"]
        for action in ("sync", "claim", "result"):
            assert "post" in routes["/client/v1/updates/" + action]

        first = [APP, BOT, OTHER]
        assert await post(client, host, "sync", targets=first) == {"pending": []}
        assert await service.inventory(scene.member) == []
        items = {item["id"]: item for item in await service.inventory(owner)}
        assert all(item["host"] == "Laptop" for item in items.values())
        assert set(items) == {"desktop", "server", "other"}
        bad = await client.post("updates/sync", headers=host, json={"targets": [BOT, BOT]})
        assert bad.status_code == 422
        forged = await client.post(
            "updates/sync", headers=host, json={"targets": [], "device_id": "other"}
        )
        assert forged.status_code == 422
        changed = [dict(APP, reference="build-C"), BOT, OTHER]
        await post(client, host, "sync", targets=changed)
        after = {item["id"]: item["token"] for item in await service.inventory(owner)}
        assert after["desktop"] != items["desktop"]["token"]
        assert after["server"] == items["server"]["token"]
        await scene.admin("model list")
        async with database.read_session() as reader:
            event = await reader.scalar(
                select(ChatEventModel.id).order_by(ChatEventModel.id.desc())
            )
        assert event is not None
        request = str(uuid4())
        tokens = (after["server"], items["desktop"]["token"], after["other"], after["server"])
        rows = await submit(service, owner, request, *tokens, event=event)
        assert [row["status"] for row in rows] == ["pending", "failed", "failed"]
        assert rows == await submit(service, owner, request, *tokens, event=event)
        with pytest.raises(ClientError, match="idempotency_conflict"):
            await submit(service, owner, request, after["desktop"], event=event)
        assert await service.status(scene.member, request) == []
        async with database.read_session() as reader:
            audits = (
                await reader.scalars(
                    select(AdminOperationEventModel).where(
                        AdminOperationEventModel.control_request_id == request
                    )
                )
            ).all()
        assert len(audits) == 1 and audits[0].actor_principal_id == owner
        assert audits[0].capability == "update"
        operation = rows[0]["operation_id"]
        follow_up = str(uuid4())
        duplicate = await submit(service, owner, follow_up, *tokens)
        assert duplicate[0] == dict(rows[0], request_id=follow_up)
        assert duplicate == await submit(service, owner, follow_up, *tokens)
        receipt = dict(operation_id=operation, status="succeeded", detail="verified")
        assert not (await post(client, host, "result", **receipt))["recorded"]
        for who in (second, outsider):
            assert (await post(client, who, "sync", targets=changed))["pending"] == []
            assert not (await post(client, who, "claim", operation_id=operation))["claimed"]
        jobs = (await post(client, host, "sync", targets=changed))["pending"]
        assert jobs == [dict(operation_id=operation, status="pending", target=BOT)]
        claims = await asyncio.gather(
            *(post(client, host, "claim", operation_id=operation) for _ in range(2))
        )
        assert sum(item["claimed"] for item in claims) == 1
        checking = str(uuid4())
        (joined,) = await submit(service, owner, checking, after["server"])
        assert joined == dict(rows[0], request_id=checking, status="running")
        for who in (second, outsider):
            assert not (await post(client, who, "result", **receipt))["recorded"]

        # Recreate both the API and the update service over the same SQLite database.
        service = ManagedUpdates(database)
        async with desktop(scene) as resumed:
            (running,) = (await post(resumed, host, "sync", targets=[]))["pending"]
            assert running == {**jobs[0], "status": "running"}
            assert not (await post(resumed, host, "claim", operation_id=operation))["claimed"]
            unknown = dict(receipt, status="unknown", detail="restart")
            assert (await post(resumed, host, "result", **unknown))["recorded"]
            assert (await service.status(owner, None))[0]["status"] == "unknown"
            assert (await post(resumed, host, "sync", targets=changed))["pending"] == []
            assert (await post(resumed, host, "result", **receipt))["recorded"]
            assert (await post(resumed, host, "result", **receipt))["recorded"]
            assert not (await post(resumed, host, "result", **unknown))["recorded"]
        final = await service.status(owner, request)
        assert final == await submit(service, owner, request, *tokens, event=event)
        assert final[0]["status"] == "succeeded" and final[0]["detail"] == "verified"
        assert final[0]["operation_id"] == operation
        assert (await service.status(owner, follow_up))[0] == dict(final[0], request_id=follow_up)
        assert await service.status(owner, None) == [dict(final[0], request_id=checking)]

        retired = next(
            item
            for item in await service.inventory(owner)
            if item["host"] == "Laptop" and item["id"] == "desktop"
        )
        revoke_request = str(uuid4())
        (waiting,) = await submit(service, owner, revoke_request, retired["token"])
        assert waiting["status"] == "pending"
        identity = scene.app.client_identity
        old = await identity.authenticate(host["Authorization"].split()[1])
        current = await identity.authenticate(second["Authorization"].split()[1])
        await identity.revoke(current, old.device_id, str(uuid4()))
        revoked = await client.post("updates/sync", headers=host, json={"targets": first})
        assert revoked.status_code == 401
        await identity.delete(current, old.device_id, str(uuid4()))
        (cancelled,) = await service.status(owner, revoke_request)
        assert cancelled["status"] == "failed"
        assert cancelled["operation_id"] == waiting["operation_id"]
        assert await service.status(owner, request) == final
        assert all(item["host"] == "Other" for item in await service.inventory(owner))
        artifact(
            "handoff",
            shared_operation=operation,
            statuses=[item["status"] for item in final],
            claims=sorted(item["claimed"] for item in claims),
            reclaimed=False,
            audit_rows=len(audits),
            replayed_same=True,
            revoked=revoked.status_code,
            historical_receipt_preserved=True,
        )


async def test_deployment_and_current_device_authority(database, tmp_path):
    from yuki.client_api.updates import ManagedUpdates

    service = ManagedUpdates(database)
    async with ManageScene(database, tmp_path) as scene, desktop(scene) as client:
        owner = scene.owner
        host = await pair(scene, owner, "Laptop")
        stranger = await pair(scene, scene.member, "Other")
        await post(client, stranger, "sync", targets=[BOT, APP])
        assert [item["scope"] for item in await service.inventory(scene.member)] == ["device"]
        await post(client, host, "sync", targets=[BOT, APP])
        offers = {item["id"]: item["token"] for item in await service.inventory(owner)}
        (foreign,) = await submit(service, scene.member, str(uuid4()), offers["desktop"])
        assert foreign["status"] == "failed"
        admin, application = await submit(
            service, owner, str(uuid4()), offers["server"], offers["desktop"]
        )
        async with database.immediate_session() as writer:
            (await writer.get(CanonicalPersonModel, owner)).is_superuser = False
        assert not (await post(client, host, "claim", operation_id=admin["operation_id"]))[
            "claimed"
        ]
        assert (await post(client, host, "claim", operation_id=application["operation_id"]))[
            "claimed"
        ]
        assert (
            await post(
                client,
                host,
                "result",
                operation_id=application["operation_id"],
                status="failed",
                detail="cancelled",
            )
        )["recorded"]
        assert [item["status"] for item in await service.status(owner, None)] == [
            "failed",
            "failed",
        ]
        later = str(uuid4())
        (withdrawn,) = await submit(service, owner, later, offers["desktop"])
        assert (await post(client, host, "sync", targets=[]))["pending"] == []
        assert not (await post(client, host, "claim", operation_id=withdrawn["operation_id"]))[
            "claimed"
        ]
        assert (await service.status(owner, None))[0]["status"] == "failed"
        assert (await service.status(owner, None))[0]["request_id"] == later
        assert await service.inventory(owner) == []
        assert await PeopleRepository(database).delete_person_id(scene.member, NO_NATIVE_TASKS)
        async with database.read_session() as reader:
            for model in (UpdateOperationModel, UpdateSelectionModel):
                assert (
                    await reader.scalar(select(model).where(model.person_id == scene.member))
                    is None
                )
        assert (await service.status(owner, None))[0]["request_id"] == later
        artifact(
            "authority",
            forgotten_person_cleared=True,
            other_person=foreign["status"],
            deployment_claim=False,
            revoked_pending="failed",
            device_result="failed",
            queue_empty=True,
        )


def test_upgrade_before_desktop_enrollment(tmp_path, monkeypatch):
    path = tmp_path / "db.sqlite"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path.as_posix()}")
    config = Config("alembic.ini")
    command.upgrade(config, "0186")
    command.upgrade(config, "0187")
    command.upgrade(config, "0187")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("select version_num from alembic_version").fetchone() == ("0187",)
        assert db.execute("pragma foreign_key_check").fetchall() == []
        assert db.execute("pragma integrity_check").fetchone() == ("ok",)
    artifact("migration", version="0187", foreign_keys="ok", integrity="ok")
