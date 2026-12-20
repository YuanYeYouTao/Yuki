"""Observe direct invocation re-entry with a different frozen manifest.

Failure cases identified before the probe:
* The declaration change only alters a supplied string, leaves the computed
  revision unchanged or changes the actual tool under test.
* Owner, chain, sequence, call ID, operation key, tool or arguments drift
  between attempts, falsely attributing an identity conflict to the manifest.
* Before any T1 intent, a new declaration silently claims an old unrecorded
  invocation. A T1-only intent executes twice, loses its original metadata or
  consumes a tool allowance on refusal.
* With T2 committed and no result, a retry executes an unknown operation,
  counts it again or mislabels the outcome as confirmed.
* With a settled T3 result, a changed declaration replaces the original fact,
  prevents direct invocation reuse, or triggers another handler call.
* Returning to the stored revision cannot continue a prepared intent or
  recover a settled result. Work and root tool reservations diverge.

Temporary SQLite and a stub send handler only. Rebuild both manifests with
MainAgentContract.definitions. Inject one synthetic management description
edit before freezing the second. Keep the original send declaration and
direct invocation identity fixed. This probes InvocationService, not the
automatic WorkSession resume policy, model, gateway or a binary deployment.

Run from the repository root with the development environment:
probe=docs/architecture/experiments/work-review-2026-12-12/manifest_probe.py
python -B -m pytest -q -p tests.conftest -p no:cacheprovider "$probe"
Set RECORD_MANIFEST_PROBE=1 to replace manifest.json. Otherwise compare it.
"""

import json
import os
import shutil
from dataclasses import replace
from itertools import product
from pathlib import Path
from types import SimpleNamespace

from tests.conftest import build_harness, make_settings
from tests.integration.test_invocation_crash_windows import facts
from tests.support.work_session import invoke_tool
from tests.unit.test_tool_effect_audit import active_work

from yuki.capabilities.invocation import direct_invocations
from yuki.domain.messages import ToolCall, ToolFunction
from yuki.persistence.database import Database
from yuki.runtime.work_repository import WorkConflict
from yuki.services import main_agent_contract as manifest
from yuki.workspace.short_state import ShortState
from yuki.workspace.store import WorkspaceStore

OUTPUT = Path(__file__).with_name("manifest.json")
RESULT = '{"ok":true,"data":{"marker":"first-result"}}'


async def revisions(database, folder, patch):
    chat = build_harness(database, make_settings(database.url)).processor._chat
    state = ShortState(WorkspaceStore(folder / "workspace"))
    original = manifest.MainAgentContract(chat, state)
    edited = manifest.MainAgentContract(chat, state)
    before = await original.definitions()
    controls = manifest.work_control_tools

    def change_description():
        return tuple(
            replace(tool, description=tool.description + " Synthetic description change.")
            if tool.name == "manage_task"
            else tool
            for tool in controls()
        )

    patch.setattr(manifest, "work_control_tools", change_description)
    after = await edited.definitions()
    assert [a.name for a, b in zip(before, after, strict=True) if a != b] == ["manage_task"]
    assert any(tool.name == "send" for tool in after)
    assert original.revision and edited.revision and original.revision != edited.revision
    return original.revision, edited.revision


async def observe(db, folder, old, new, stage, *, changed):
    _, session, _ = await active_work(db, folder)
    control = session.control
    repo = control.repository
    owner = control.current["id"]
    runtime = SimpleNamespace(work_control=control)
    call = ToolCall("original", ToolFunction("send", '{"text":"fixture"}'))

    def bind(revision):
        return direct_invocations((call,), runtime, manifest_revision=revision)[0]

    original, updated = bind(old), bind(new)
    key = original.identity.operation_id
    assert original.identity == updated.identity and original.identity.owner_execution_id == owner
    assert {**original.durable_metadata(), "manifest_revision": new} == updated.durable_metadata()
    dispatches = []

    async def handler():
        dispatches.append(key)
        return RESULT

    async def attempt(invocation):
        prior = len(dispatches)
        try:
            value = await invoke_tool(session, call, handler, invocation=invocation)
        except WorkConflict as exc:
            assert str(exc) == "invocation_content_conflict" and len(dispatches) == prior
            return str(exc)
        if value == RESULT:
            return "handler_called" if len(dispatches) > prior else "receipt_reused"
        assert json.loads(value)["uncertain"] and len(dispatches) == prior
        return "unknown"

    if stage in {"T1", "T2"}:
        assert await repo.prepare_effect(
            control.lease,
            owner,
            key,
            "tool",
            invocation=original.durable_metadata(),
            outcome={"tool": "send", "side_effecting": True},
        )
        if stage == "T2":
            # Simulate losing the dispatch confirmation, before invoking the stub.
            assert await repo.admit_dispatch(control.lease, owner, key)
    elif stage == "T3":
        assert await attempt(original) == "handler_called"
    before = len(dispatches)
    first = await attempt(updated if changed else original)
    receipt, work_tools, root_tools = await facts(db, key)
    assert work_tools == (root_tools or 0)
    first_count = len(dispatches)
    second = await attempt(original)
    final, work_total, root_total = await facts(db, key)
    assert final["invocation"]["owner_execution_id"] == owner
    assert final["invocation"]["operation_id"] == key
    assert receipt["invocation"]["manifest_revision"] == final["invocation"]["manifest_revision"]
    assert work_total == root_total == 1
    assert len(dispatches) == (0 if stage == "T2" else 1)
    return {
        "handlers_before": before,
        "first_attempt": first,
        "handlers_added": first_count - before,
        "root_tools_after_first": root_tools,
        "then_original_revision": second,
        "handlers_added_on_original": len(dispatches) - first_count,
        "final_root_tools": root_total,
        "stored_revision": "original"
        if final["invocation"]["manifest_revision"] == old
        else "edited",
    }


async def test_manifest_probe(database, tmp_path, _database_template, monkeypatch):
    with monkeypatch.context() as patch:
        old, new = await revisions(database, tmp_path, patch)
    cases = {}
    for stage, changed in product(("before_T1", "T1", "T2", "T3"), (False, True)):
        folder = tmp_path / f"{stage}-{changed}"
        folder.mkdir()
        path = folder / "test.db"
        shutil.copyfile(_database_template, path)
        db = Database(f"sqlite+aiosqlite:///{path}")
        try:
            result = await observe(db, folder, old, new, stage, changed=changed)
            cases.setdefault(stage, {})["edited" if changed else "original"] = result
        finally:
            await db.close()
    data = {
        "scope": "Direct InvocationService re-entry with one owner and operation ID per case",
        "edit": "Real manifest digests computed with a synthetic manage_task description change",
        "tool": "Unchanged send with stub handler",
        "T2": "Dispatch admitted, handler not reached, outcome unknown",
        "cases": cases,
    }
    encoded = json.dumps(data, sort_keys=True, indent=2) + "\n"
    if os.environ.get("RECORD_MANIFEST_PROBE") == "1":
        OUTPUT.write_text(encoded, encoding="utf-8")
    assert OUTPUT.read_text(encoding="utf-8") == encoded
