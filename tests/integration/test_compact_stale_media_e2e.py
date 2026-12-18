"""An old tool image whose source first fails at the execution-compact dispatch (#894, #877).

Failure cases, written before the test (T4–T6 in
docs/architecture/experiments/agent-os-2026-12-17/b/plan.md):

* T4 the viewed file is deleted, and the first request that rechecks it is the execution
  compaction bought at the soft trigger: the turn fails, the compaction or the next normal
  request carries the old pixels, the failure is rechecked more than once, or a normal
  request already paid is sent again (HTTP bodies exceed scripted replies plus compactions);
* T5 a fixed inbound image whose source fails at that same point is dropped silently
  instead of failing;
* T6 no artifact when an assertion fails.

A probe run with the trigger out of reach measures each request's prepared input size;
the measured run puts the soft trigger one token below the third request, so the first
two requests stay normal and the third prepares an execution compaction. The scripted
replies carry no usage, so the trigger compares this local estimate: the shared replies'
fixed 10-token usage would anchor it (#903, the same chain's previous real input) to about
100 tokens, and no compaction would be prepared. The real
Runner, Chat Completions / Responses / Gemini adapters, WorkspaceService and inspector,
and a testing Manager's file layer run here; only model replies are scripted at the HTTP
boundary. Artifact: ``test-results/compact-stale-media-e2e/<dialect>-<case>.json``.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.integration.test_stale_observed_media_e2e import (
    WITHHELD,
    FileBackend,
    observation_notes,
    runtime,
    setup,  # noqa: F401  (fixture)
)
from tests.integration.test_tool_media_long_loop_e2e import (
    DIALECTS,
    executor,
    final_text,
    tool_call,
    wire_images,
    wire_texts,
)

from yuki.concurrency import ConcurrencyManager
from yuki.domain.messages import ChatMessage
from yuki.llm.request_media import MediaSourceUnavailable
from yuki.services.agent_runner import AgentRunner
from yuki.services.context_compaction import EXECUTION_COMPACT_INSTRUCTION
from yuki.services.turn_execution import TurnExecution

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Manager safe FDs require POSIX")

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "compact-stale-media-e2e"
STEPS = [("view_file", {"path": "a.png"}), ("run_command", {"op": "rm", "path": "a.png"})]


def unmetered(reply: dict) -> dict:
    return {key: value for key, value in reply.items() if key not in {"usage", "usageMetadata"}}


def is_compact(body: dict) -> bool:
    return any(text.startswith(EXECUTION_COMPACT_INSTRUCTION) for text in wire_texts(body))


async def run(env, backend, dialect, messages, *, trigger, bodies=None):
    bodies = [] if bodies is None else bodies

    def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if is_compact(body):
            return httpx.Response(200, json=unmetered(final_text(dialect)))  # a text-only summary
        index = sum(not is_compact(b) for b in bodies)
        if index <= len(STEPS):
            name, arguments = STEPS[index - 1]
            return httpx.Response(
                200,
                json=unmetered(tool_call(dialect, f"{name}-{index}", name, arguments, index)),
            )
        return httpx.Response(200, json=unmetered(final_text(dialect)))

    kind, protocol = DIALECTS[dialect]
    config = replace(
        env.config, context=replace(env.config.context, compact_trigger_tokens=trigger)
    )
    async with httpx.AsyncClient(
        base_url="https://offline.invalid", transport=httpx.MockTransport(transport)
    ) as client:
        provider = kind(
            base_url="https://offline.invalid",
            api_key="synthetic",
            timeout_seconds=5,
            max_retries=0,
            client=client,
        )
        models = executor(provider, protocol)
        try:
            result = await AgentRunner(models, ConcurrencyManager()).run(
                messages, runtime(config), backend
            )
        finally:
            await models.close()
    return result, bodies


def measuring(monkeypatch) -> tuple[list[int], list[int]]:
    """Prepared input sizes per request, and how many compactions were prepared."""
    sizes: list[int] = []
    compactions: list[int] = []
    prepare, compact = TurnExecution._prepare_capacity, TurnExecution.compact_current

    def record(self, request):
        prepared = prepare(self, request)
        sizes.append(prepared.input_tokens)
        return prepared

    async def count(self, *args, **kwargs):
        compactions.append(len(sizes))
        return await compact(self, *args, **kwargs)

    monkeypatch.setattr(TurnExecution, "_prepare_capacity", record)
    monkeypatch.setattr(TurnExecution, "compact_current", count)
    return sizes, compactions


def write(dialect: str, case: str, facts: dict[str, Any]) -> None:
    ARTIFACT.mkdir(parents=True, exist_ok=True)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    (ARTIFACT / f"{dialect}-{case}.json").write_text(
        json.dumps({"source_revision": revision, **facts}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )


def picture_back(owner) -> None:
    from tests.integration.test_stale_observed_media_e2e import picture

    (owner.files.root / "a.png").write_bytes(picture((10, 200, 10)))


@pytest.mark.parametrize("dialect", ["chat_completions", "responses", "gemini"])
async def test_old_view_first_failing_at_compact_dispatch_is_withheld(setup, dialect, monkeypatch):  # noqa: F811
    env, owner = setup
    question = (ChatMessage("user", "看一下 a.png 再收拾"),)
    facts: dict[str, Any] = {"dialect": dialect, "case": "compact_cleanup"}
    try:
        sizes, compactions = measuring(monkeypatch)
        probe, probe_bodies = await run(
            env, FileBackend(env, owner), dialect, question, trigger=10**9
        )
        facts["probe"] = {
            "sizes": list(sizes),
            "http": len(probe_bodies),
            "result": probe.text,
            "compactions": list(compactions),
        }
        trigger = sizes[2] - 1
        picture_back(owner)
        sizes.clear()
        backend = FileBackend(env, owner)
        result, bodies = await run(env, backend, dialect, question, trigger=trigger)
        compacts = [i for i, body in enumerate(bodies) if is_compact(body)]
        facts.update(
            trigger=trigger,
            sizes=list(sizes),
            result=result.text,
            http=len(bodies),
            compact_bodies=compacts,
            compactions_prepared_at=list(compactions),
            images_per_body=[len(wire_images(dialect, body)) for body in bodies],
            notes_per_body=[len(observation_notes(body)) for body in bodies],
            validations=backend.validations,
        )
    finally:
        write(dialect, "compact_cleanup", facts)
    # The probe stays a plain three-request turn below the trigger.
    assert probe.text == "done" and len(probe_bodies) == 3 and facts["probe"]["compactions"] == []
    # The measured run did prepare a compaction at the third request.
    assert compactions and compactions[0] == 3, compactions
    # T4: the turn finishes; the failure is seen once, with its reason; nothing after it
    # carries the old pixels; normal requests are not repeated.
    assert result.text == "done"
    failed = [entry["failed"] for entry in backend.validations if "failed" in entry]
    assert failed == [[("/workspace/a.png", "FileNotFoundError")]], backend.validations
    normal = [body for body in bodies if not is_compact(body)]
    assert len(normal) == len(STEPS) + 1
    assert len(wire_images(dialect, normal[1])) == 1  # the view was carried while it was valid
    for body in bodies[2:]:
        assert wire_images(dialect, body) == []
    assert observation_notes(normal[-1]) or any(is_compact(body) for body in bodies)
    for body in bodies:
        assert all(WITHHELD not in text or "FileNotFoundError" in text for text in wire_texts(body))


async def test_inbound_image_failing_at_compact_dispatch_keeps_failing(setup, monkeypatch):  # noqa: F811
    """T5: a fixed inbound image is not a tool observation; its failure is not withheld."""
    env, owner = setup
    backend = FileBackend(env, owner)
    viewed = await backend.workspace.execute("view_file", {"path": "a.png", "question": "看"})
    fixed = (ChatMessage("user", "这是附图，看一下再收拾", images=tuple(viewed.images)),)
    sizes, compactions = measuring(monkeypatch)
    probe_bodies: list[dict] = []
    # Without a trigger the deleted inbound source fails the third normal request.
    with pytest.raises(MediaSourceUnavailable):
        await run(
            env,
            FileBackend(env, owner),
            "chat_completions",
            fixed,
            trigger=10**9,
            bodies=probe_bodies,
        )
    facts: dict[str, Any] = {
        "case": "inbound",
        "probe_sizes": list(sizes),
        "probe_http": len(probe_bodies),
        "probe_compactions": list(compactions),
    }
    trigger = sizes[2] - 1
    picture_back(owner)
    sizes.clear()
    bodies: list[dict] = []
    try:
        with pytest.raises(MediaSourceUnavailable) as caught:
            await run(
                env,
                FileBackend(env, owner),
                "chat_completions",
                fixed,
                trigger=trigger,
                bodies=bodies,
            )
        facts.update(
            trigger=trigger,
            http=len(bodies),
            compactions_prepared_at=list(compactions),
            failures=sorted(set(caught.value.failures.values())),
        )
    finally:
        write("chat_completions", "inbound", facts)
    assert len(probe_bodies) == 2 and facts["probe_compactions"] == []
    # The failure surfaced at the compaction prepared for the third request; nothing more
    # was sent, and the inbound image was not silently dropped.
    assert compactions == [3] and len(bodies) == 2
    assert facts["failures"] == ["FileNotFoundError"]
