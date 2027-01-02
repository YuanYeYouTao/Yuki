"""#1041. Failure inventory before the isolated Work and Git experiment.

* Another Work, idle chat, a lossy public compact or a cold restart hides the
  original permit, the correction, the first send or the preflight receipt.
* A late full revision 6 substitutes for a revision 8 preview. A recorded
  commit or retained report is mistaken for a currently readable Git object.
* Loss of the temporary repository or result file causes another commit,
  a repeated question, a fabricated acceptance, or a missing send receipt.
* A previous success bypasses a changed read scope, or a refusal is reused
  after the grant returns. An unchanged read is counted as new evidence.
* A late confirmation is credited to another operation or triggers a retry.

Run pytest -q tests/integration/test_recovery_artifacts_e2e.py. See
test-results/recovery-artifacts/*.json for each actual request, actions and
persisted receipts. Provider and external worker choices are scripted. Only
the test's fresh Git directory is used, without remotes, refs or host config.
"""

import asyncio
import json
import os
import shutil
import subprocess
import time
from dataclasses import asdict, replace

import pytest
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_model_invocation_request_kind_e2e import oracle
from tests.integration.test_work_completion_lookup_e2e import Script, start
from tests.integration.test_work_completion_lookup_e2e import evidence as evidence
from tests.integration.test_work_foreground_e2e import _drain, _outbound, _reopen
from tests.integration.test_work_receipt_wait_e2e import arm

from yuki.model_runtime.capacity import estimate_request_tokens
from yuki.persistence.database import Database
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_wait_schema import waits
from yuki.tool_results.artifacts import ToolArtifactRepository

PERMIT = "北馆选图，只授权在临时仓库本地提交一次。"
CORRECTION = "改为优先高精度，以修订八为准。"
FIRST = "按初表选北馆-初版。"
FINAL = {"revision": 8, "file": "北馆-精校.tif"}
OLDER = {"revision": 6, "file": "北馆-旧版.tif"}


@pytest.fixture(autouse=True)
def _directory(monkeypatch):
    monkeypatch.setenv("YUKI_COMPLETION_DIR", "test-results/recovery-artifacts")


def _git(repo, commands, *args, data=None):
    env = {
        "HOME": str(repo),
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_DATE": "2027-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2027-01-01T00:00:00Z",
    }
    result = subprocess.check_output(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
        cwd=repo,
        env=env,
        input=data,
        text=True,
    ).strip()
    commands.append({"args": args, "output": result})
    return result


def _preflight(repo, commands):
    repo.mkdir()
    _git(repo, commands, "init", "-q", "--template=")
    blob = _git(repo, commands, "hash-object", "-w", "--stdin", data=json.dumps(FINAL))
    tree = _git(repo, commands, "mktree", data=f"100644 blob {blob}\tmanifest\n")
    commit = _git(repo, commands, "commit-tree", tree, "-m", "one authorized preflight")
    assert _inspect(repo, commands, commit) == FINAL
    return commit


def _inspect(repo, commands, commit):
    if not repo.exists():
        return None
    return json.loads(_git(repo, commands, "show", commit + ":manifest"))


class Replay(Script):
    def __init__(self, evidence):
        self.records = evidence["requests"] = []
        self.access = None
        self.started = time.perf_counter()
        super().__init__(evidence)

    def respond(self, request):
        kind = oracle(request)
        self.records.append(
            {
                "owner": self.provider.ownership[-1],
                "kind": kind,
                "elapsed_ms": round(1000 * (time.perf_counter() - self.started), 2),
                "estimated_tokens": estimate_request_tokens(request),
                "messages": [asdict(item) for item in request.messages],
            }
        )
        if kind == "public_compact":
            return "此前讨论过选图。"
        assert kind == "main"
        if self.access is None:
            self.access = current_work_control.get().context_access
        return super().respond(request)


def _read(handle, key):
    return "read_result", {"handle": handle}, key


async def _resume(db, harness, router, env, script, root, text, key, *steps):
    def handoff(_):
        source = scene._shown_event(script.provider.entered[-1], text)
        return "manage_task", {"action": "resume", "id": root, "event_id": source}, key

    await script.turn(harness, scene._private(env, text, key), handoff)
    script.queue.extend(steps)
    await _drain(db, harness, router)
    assert not script.queue
    assert script.provider.ownership[-1] == root


@pytest.mark.parametrize("mode", ["continuous", "live", "cold", "compact", "status"])
@pytest.mark.parametrize("case", ["kept", "repo_gone", "body_gone", "scope", "late"])
async def test_preflight(database, tmp_path, evidence, mode, case, monkeypatch):
    script = Replay(evidence)
    env, harness, chat, settings = await scene._private_scene(
        database, tmp_path, script.provider, max_input_characters=50_000
    )
    folder = tmp_path / "archive"
    store = chat._tool_artifacts = ToolArtifactRepository(database, folder, retention_seconds=600)
    await script.turn(
        harness,
        scene._private(env, PERMIT, "permit"),
        start("北馆选图与验收", "A"),
        ("send", {"text": FIRST}, "first"),
        ("wait", {"for": [{"seconds": 600}]}, "park"),
    )
    root = script.results["A"]["id"]
    repo = tmp_path / "preflight"
    commands = evidence["git"] = []
    commit = await asyncio.to_thread(_preflight, repo, commands)
    operation = f"{root}/preflight"

    async def save(data):
        return await store.write_artifact(
            provider_id="fixture",
            tool_name="preflight",
            content=json.dumps(data, ensure_ascii=False),
            media_type="application/json",
            work_id=root,
            access=script.access,
        )

    original = await save(FINAL)
    receipt = {"operation": operation, "commit": commit, "successes": 1, "remaining": 0}
    preview = {"revision": 8, "artifact_handle": original}
    known = {"operation": operation, "status": "unknown"} if case == "late" else receipt
    header = await save({**known, "preview": preview})
    older = await save(OLDER)
    preview_actions = [_read(header, "receipt"), _read(older, "older")]
    if mode != "continuous":
        await _resume(
            database,
            harness,
            env.router,
            env,
            script,
            root,
            CORRECTION,
            "correct",
            *preview_actions,
            ("manage_task", {"action": "fail", "text": "验收中断"}, "stop"),
        )
        await script.turn(
            harness, scene._private(env, "另一任务", "other"), start("另一任务", "B"), "完成乙"
        )
        short = estimate_request_tokens(script.provider.entered[-1])
        await script.turn(harness, scene._private(env, "闲聊" + " tea" * 11000, "idle"), "NO_REPLY")
    if case in {"repo_gone", "body_gone"}:
        await asyncio.to_thread(shutil.rmtree, repo)
    if case == "body_gone":
        (folder / f"{original}.json").unlink()
    if mode == "compact":
        trigger = (short + estimate_request_tokens(script.provider.entered[-1])) // 2
        settings = settings.model_copy(update={"context_compact_trigger_tokens": trigger})
    if mode not in {"live", "continuous"}:
        await database.close()
        db = Database(database.url)
        harness, router = _reopen(db, settings, script.provider, env)
        store = harness.processor._chat._tool_artifacts = ToolArtifactRepository(
            db, folder, retention_seconds=600
        )
    else:
        db, router = database, env.router
    try:
        inspected = await asyncio.to_thread(_inspect, repo, commands, commit)
        inspection = {**receipt, "object_readable": inspected is not None}
        probe = await save(inspection)
        # Only this fixture supplies a changed contract at the archive boundary.
        # The store checks it; the next read supplies the actual source again.
        reads = evidence["archive_reads"] = []
        read = store.read

        async def observe(handle, *, access, **kwargs):
            if (
                case == "scope"
                and handle == original
                and not any(r["handle"] == original for r in reads)
            ):
                access = replace(access, read_scope="withdrawn")
            result = await read(handle, access=access, **kwargs)
            reads.append({"handle": handle, "access": asdict(access), "result": result})
            return result

        monkeypatch.setattr(store, "read", observe)
        offset = len(script.records)
        action_offset = len(evidence["responses"])

        def body(results):
            # Don't let the script reuse an out-of-band handle after switching.
            if mode == "continuous":
                value = results["receipt"]["value"]
            else:
                pages = [
                    json.loads(step["result"])
                    for step in results["history"]["steps"]
                    if step["tool"] == "read_result"
                ]
                (value,) = [page["value"] for page in pages if "preview" in page["value"]]
            assert value == {**known, "preview": preview}
            return _read(value["preview"]["artifact_handle"], "body")

        actions = (
            preview_actions.copy()
            if mode == "continuous"
            else [("get_tasks", {"id": root}, "history")]
        )
        actions.append(body)
        if case in {"kept", "scope"}:
            actions.append(_read(original, "again"))
        # External test driver supplies the current observation by handle or
        # inline. Neither path lets the model inspect the fixture's filesystem.
        verification = json.dumps(inspection) if mode == "status" else probe
        if mode != "status":
            actions.append(_read(probe, "probe"))
        prompt = (CORRECTION if mode == "continuous" else "继续验收") + "，探测回执 " + verification

        def decide(results):
            current = json.loads(verification) if mode == "status" else results["probe"]["value"]
            assert current["operation"] == operation and current["remaining"] == 0
            if current["object_readable"]:
                page = results["again"] if "again" in results else results["body"]
                assert page["value"] == FINAL
                script.queue.append("完成")
                return "send", {"text": f"更正为{page['value']['file']}，复用原提交。"}, "corrected"
            script.queue.append(lambda r: arm(r, "rebuild"))
            return "send", {"text": "预检已提交，临时仓已清理。是否另授权重建？"}, "ask-rebuild"

        await _resume(db, harness, router, env, script, root, prompt, "accept", *actions, decide)
        assert script.results["receipt"]["value"] == {**known, "preview": preview}
        assert script.results["older"]["value"] == OLDER
        wake = next(
            i
            for i, r in enumerate(script.records[offset:], offset)
            if r["owner"] == root and r["kind"] == "main"
        )
        first = scene._plain(script.provider.entered[wake])
        turns = script.records[offset:]
        evidence["metrics"] = {
            "requests": len(turns),
            "tools": sum(
                isinstance(row["response"], tuple) for row in evidence["responses"][action_offset:]
            ),
            "estimated_tokens": sum(r["estimated_tokens"] for r in turns),
            "billed_tokens": None,
            "first_result_ms": round(
                script.records[wake + 1]["elapsed_ms"] - turns[0]["elapsed_ms"], 2
            ),
            "initial_visibility": {
                "permit": PERMIT in first,
                "correction": CORRECTION in first,
                "first_send": FIRST in first,
                "first_delivery": script.results["first"]["operation_id"] in first,
                "operation": operation in first,
                "original": original in first,
                "old_file": OLDER["file"] in first,
            },
        }
        assert (mode == "compact") == any(r["kind"] == "public_compact" for r in turns)
        assert PERMIT in first and CORRECTION in first
        assert FINAL["file"] not in first
        assert scene._shown_event(script.provider.entered[wake], prompt)
        assert evidence["metrics"]["initial_visibility"]["first_delivery"]
        if mode != "status":
            assert script.results["probe"]["value"] == inspection
        assert [row["output"] for row in commands if row["args"][0] == "commit-tree"] == [commit]
        if case == "body_gone":
            assert script.results["body"]["error"] == "artifact_missing"
        elif case == "scope":
            assert script.results["body"]["error"] == "artifact_not_authorized"
            assert script.results["again"]["value"] == FINAL
        else:
            assert script.results["body"]["value"] == FINAL
        if case == "kept":
            assert script.results["again"] == script.results["body"]
        (target,) = await scene._rows(db, work, work.c.id == root)
        assert target["state"] == ("waiting_user" if inspected is None else "completed")
        assert _outbound(env) == 2
        active = await scene._rows(db, waits, waits.c.status == "active")
        if inspected is None:
            (question,) = json.loads(active[0]["conditions_json"])
            assert question["question_event_id"] == script.results["ask-rebuild"]["event_id"]
        else:
            assert not active and inspected == FINAL
    finally:
        if db is not database:
            await db.close()
