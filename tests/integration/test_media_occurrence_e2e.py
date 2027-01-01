"""A media observation belongs to one call in one paid response.

Failure matrix before implementation:
- A B C D E A and A B C D E F with equal pixels, fresh and reused local IDs.
  An earlier removal must not eat the new read or move source validation.
  The Responses same-ID, different-result collision remains a protocol error.
- Different calls in one response read one source. Pair each receipt once,
  even when restoring an incomplete batch. A text result carries no pixels.
- A revoked newer occurrence shares pixels with a valid older one and a
  fixed input. Only the revoked occurrence is elided, including on retries.
  The next fresh read must be eligible even when the call ID is reused.
- A native checkpoint after a second response must retain Host sources at
  cold restore without copying pixels or replaying the call. A legacy image
  whose source was never persisted cannot borrow a newer source.
- A new chain containing only historical media must not suppress a new call.
- Call IDs containing the Host display separator must survive a partly
  paired round. Restoration must also work with a text-only result first,
  including a checkpoint containing an observation from before #804.
- An initial Host image evicted or withheld in a later request must stay
  text across a cold stop, including the Host blocks inserted on rebase.
  Keep the original prefix and fixed images intact.
- A compact prefix may put a native replay image back in the prior delta.
  The original omission or failed source check must follow it there.
- Business rebase must keep exactly the same selected tool images on a
  live transcript as on the restored one, including its still-unpaid delta.
- Prior prefix, opaque reasoning and signature, fixed input, repeated
  preparation, private media lifetime and source failure after admission
  must keep the original protocol and budget semantics.

Artifacts go to test-results/computer-browser/media/occurrence-*.json.
"""

import json
from dataclasses import replace

import pytest
from tests.integration import test_tool_media_long_loop_e2e as m
from tests.support.work_effect_results_helpers import owned_session
from tests.support.work_session import WorkSession, invoke_tool
from tests.support.work_sources import message_source

from yuki.capabilities.media import MediaResultText
from yuki.domain.messages import (
    ChatImage,
    ChatMessage,
    ChatRequest,
    ProviderContinuation,
    ToolCall,
    ToolFunction,
)
from yuki.llm.base import LLMInvalidRequestError
from yuki.llm.request_media import (
    MEDIA_NOT_CARRIED,
    MediaSourceUnavailable,
    tool_media_observation,
)
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_journal import decode_transcript, encode_transcript
from yuki.runtime.work_repository import WorkRepository
from yuki.services.turn_execution import _dispatch_media
from yuki.services.turn_transcript import TurnTranscript


def image(path, version="v1"):
    return ChatImage(
        m.screenshot(500).data_url,
        source="workspace",
        workspace_path=path,
        version=version,
        content_hash=version,
    )


def observations(body):
    return m._observation_texts(m.wire_texts(body))


@pytest.mark.parametrize("dialect", m.DIALECTS)
@pytest.mark.parametrize("letters", ["abcdea", "abcdef"])
@pytest.mark.parametrize("reuse", [False, True])
async def test_new_read_after_eviction(database, tmp_path, dialect, letters, reuse):
    env = await m.loop_env(database, tmp_path)
    env.config = replace(env.config, vision=replace(env.config.vision, max_frames_per_turn=4))
    backend = m.ScreenshotBackend(env)
    paths = [f"shots/{letter}.png" for letter in letters]
    artifact = f"occurrence-{dialect}-{letters}-{reuse}.json"

    def script(index):
        if index > len(paths):
            return m.final_text(dialect)
        call = 1 if reuse and index == len(paths) else index
        value = m.tool_call(dialect, f"view-{call}", "view_file", {"path": paths[index - 1]}, index)
        if dialect == "gemini":
            value["candidates"][0]["content"]["parts"][0]["thoughtSignature"] = f"sig-{index}"
        return value

    if dialect == "responses" and reuse and letters.endswith("f"):
        with pytest.raises(LLMInvalidRequestError, match="conflicting results"):
            await m._run(env, backend, dialect, script, (ChatMessage("user", "read"),))
        m._write(artifact, {"rejected": "conflicting results"})
        return

    result, bodies = await m._run(env, backend, dialect, script, (ChatMessage("user", "read"),))
    counts = [len(m.wire_images(dialect, body)) for body in bodies]
    notes = observations(bodies[-1])
    m._write(
        artifact,
        {
            "counts": counts,
            "sources": backend.validated_paths,
            "observations": notes,
            "last": m._shorten(bodies[-1]),
        },
    )
    assert result.text == "done" and result.tool_calls_used == 6
    assert counts == [0, 1, 2, 3, 4, 2, 3]
    assert m.extends(bodies[-2], bodies[-1])
    assert paths[-3:] == backend.validated_paths[-1]
    assert len(notes) == len(paths)
    assert all(f"path={json.dumps(p)}；" in note for p, note in zip(paths, notes, strict=True))
    assert sum(text.count(MEDIA_NOT_CARRIED) for text in m.wire_texts(bodies[-1])) == 3
    if dialect == "gemini":
        assert [s for s in m.wire_texts(bodies[-1]) if s.startswith("sig-")] == [
            f"sig-{i}" for i in range(1, 7)
        ]


class SourceChecks(m.ScreenshotBackend):
    async def validate_images(self, images, runtime):
        await super().validate_images(images, runtime)
        failures = {img: "permission_changed" for img in images if img.workspace_path == "b.png"}
        if failures:
            raise MediaSourceUnavailable(failures)


@pytest.mark.parametrize("dialect", m.DIALECTS)
async def test_changed_source_does_not_displace_survivor(database, tmp_path, dialect):
    env = await m.loop_env(database, tmp_path)
    backend = SourceChecks(env)
    paths = ["a.png", "b.png", "c.png", "a.png"]

    def script(index):
        if index > len(paths):
            return m.final_text(dialect)
        # Responses rejects a different receipt for the same ID.
        key = index if dialect == "responses" and index == 2 else 1 if index != 3 else 3
        return m.tool_call(dialect, f"same-{key}", "view_file", {"path": paths[index - 1]}, index)

    fixed = ChatMessage("user", "read", images=(image("fixed.png", "v0"),))
    result, bodies = await m._run(env, backend, dialect, script, (fixed,))
    counts = [len(m.wire_images(dialect, b)) for b in bodies]
    m._write(
        f"occurrence-revoked-{dialect}.json",
        {
            "counts": counts,
            "checks": backend.validated_paths,
            "last": m._shorten(bodies[-1]),
        },
    )
    assert result.text == "done" and counts == [1, 2, 2, 3, 4]
    assert backend.validated_paths == [
        ["fixed.png"],
        ["fixed.png", "a.png"],
        ["fixed.png", "a.png", "b.png"],
        ["fixed.png", "a.png"],
        ["fixed.png", "a.png", "c.png"],
        ["fixed.png", "a.png", "c.png", "a.png"],
    ]
    assert sum(s.count("permission_changed") for s in m.wire_texts(bodies[-1])) == 1


async def test_distinct_calls_on_a_shared_source_and_recovered_batch(database, tmp_path):
    env = await m.loop_env(database, tmp_path)
    backend = m.ScreenshotBackend(env)
    dialect = "chat_completions"

    def script(index):
        if index != 1:
            return m.final_text(dialect)
        response = m.tool_call(dialect, "one", "view_file", {"path": "a.png"}, index)
        calls = response["choices"][0]["message"]["tool_calls"]
        calls.append({**calls[0], "id": "two"})
        return response

    initial = tool_media_observation("one", (image("a.png"),))
    result, bodies = await m._run(env, backend, dialect, script, (initial,))
    notes = observations(bodies[-1])
    m._write(
        "occurrence-fresh-chain.json", {"observations": notes, "checks": backend.validated_paths}
    )
    assert result.text == "done" and len(notes) == 3
    assert backend.validated_paths[-1] == ["a.png"] * 3
    assert all(
        f"call_id={json.dumps(k)}；" in note
        for k, note in zip(["one", "one", "two"], notes, strict=True)
    )


def _checkpoint(step, items=()):
    return ProviderContinuation(
        provider="synthetic",
        protocol="chat_completions",
        payload=(*items, {"role": "assistant", "content": f"step {step}"}),
    )


def _wire_observation(observation):
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": observation.content},
            {"type": "image_url", "image_url": {"url": observation.images[0].data_url}},
        ],
    }


def _request(transcript):
    seq = transcript.request()
    return ChatRequest(
        messages=seq.messages,
        continuation=seq.continuation,
        continuation_items=seq.items,
        request_chain_id=transcript.chain_id,
    )


@pytest.mark.parametrize("phase", ["response", "paired"])
async def test_private_checkpoint_cold_restore(database, tmp_path, phase):
    control, session, _ = await owned_session(database, tmp_path)
    first = _checkpoint(1)
    session.transcript.accept(first)
    original = image("a.png")
    call = ToolCall("view", ToolFunction("view_file", '{"path":"a.png"}'))
    await session.save("response", (call,))

    async def invoke():
        return MediaResultText('{"ok":true}', (original,))

    receipt = await invoke_tool(session, call, invoke, side_effecting=False)
    session.transcript.append_result(call.id, receipt)
    session.transcript.append_tool_media(((call.id, receipt),))
    await session.save("paired")
    observation = tool_media_observation(call.id, (original,))
    checkpoint = _checkpoint(
        2,
        (
            *first.payload,
            {"role": "tool", "tool_call_id": call.id, "content": str(receipt)},
            _wire_observation(observation),
        ),
    )
    session.transcript.accept(checkpoint)
    other = ToolCall("text", ToolFunction("help", "{}"))
    await session.save("response", (other,))

    async def answer():
        return '{"ok":true}'

    plain = await invoke_tool(session, other, answer, side_effecting=False)
    if phase == "paired":
        session.transcript.append_result(other.id, plain)
        await session.save("paired")
    variant = decode_transcript(json.loads(json.dumps(encode_transcript(session.transcript))))
    assert variant.request().continuation == checkpoint
    selected, carried = _dispatch_media(_request(variant), variant)
    assert selected == (original,) and carried == (original.data_url,)
    assert json.dumps(encode_transcript(variant)).count(original.data_url) == 1
    initial = TurnTranscript((ChatMessage("user", "next"),))
    restored = await WorkSession(control, "result-test").restore(initial)
    messages = restored.request().messages
    m._write(
        f"occurrence-checkpoint-{phase}.json",
        {
            "images": [img.workspace_path for x in messages for img in x.images],
            "calls": control.tools_started,
            "recomposed": restored.chain_id == initial.chain_id,
        },
    )
    assert [img for x in messages for img in x.images] == [original]
    assert control.tools_started == 2


@pytest.mark.parametrize("first,second", [("one", "two"), ("read；one", "read")])
@pytest.mark.parametrize("legacy", [False, True])
def test_recover_only_the_current_response_observations(first, second, legacy):
    receipt = MediaResultText('{"ok":true}', (image("a.png"),))
    previous = tool_media_observation(first, receipt.images)
    transcript = TurnTranscript((previous,))
    transcript.append(
        ChatMessage(
            "assistant",
            tool_calls=(
                ToolCall("text", ToolFunction("help", "{}")),
                ToolCall(first, ToolFunction("view_file", "{}")),
                ToolCall(second, ToolFunction("view_file", "{}")),
            ),
        )
    )
    batch = (("text", "{}"), (first, receipt), (second, receipt))
    for key, result in batch:
        transcript.append_result(key, result)
    if legacy:
        original = replace(
            previous,
            content=(
                f"[Host 工具媒体观察：call_id={first}；path=a.png；"
                "像素来自 Agent 已选且获准读取的资料，属于工具结果。]"
            ),
        )
        transcript.append(original)
    else:
        original = previous
        transcript.append_tool_media(batch[:-1])
    restored = decode_transcript(json.loads(json.dumps(encode_transcript(transcript))))
    restored.append_tool_media(batch)
    restored.append_tool_media(batch)
    notes = [m.content for m in restored.request().messages if m.images]
    m._write(f"occurrence-partial-{legacy}-{second}.json", {"observations": notes})
    assert notes == [
        previous.content,
        original.content,
        tool_media_observation(second, receipt.images).content,
    ]


@pytest.mark.parametrize(
    "dialect,rebase",
    [*((dialect, False) for dialect in m.DIALECTS), ("chat_completions_reasoning", True)],
)
@pytest.mark.parametrize("revoked", [False, True])
async def test_cold_restore_of_replaced_initial_observation(
    database, tmp_path, monkeypatch, dialect, rebase, revoked
):
    from yuki.services.turn_execution import TurnExecution

    env = await m.loop_env(database, tmp_path)
    env.config = replace(env.config, vision=replace(env.config.vision, max_frames_per_turn=4))
    backend = SourceChecks(env) if revoked else m.ScreenshotBackend(env)
    paths = ["c.png"] if revoked else [f"{c}.png" for c in "bcde"]
    old = tool_media_observation("old", (image("b.png" if revoked else "a.png"),))
    fixed = ChatMessage("user", "read", images=(image("fixed.png"),))
    initial = (fixed,) if revoked else (ChatMessage("user", "read"),)
    if not rebase:
        initial = (*initial, old)
    executions = []
    activate = TurnExecution.activate

    async def capture(execution):
        executions.append(execution)
        if rebase:
            # rebase_business adds old Host observations after the initial
            # public request, before finalize_initial splices the Host block.
            execution.state.transcript.append(old)
        return await activate(execution)

    monkeypatch.setattr(TurnExecution, "activate", capture)

    def script(index):
        if index > len(paths):
            return m.final_text(dialect)
        return m.tool_call(dialect, f"read-{index}", "view_file", {"path": paths[index - 1]}, index)

    result, bodies = await m._run(env, backend, dialect, script, initial)
    execution = executions[0]
    transcript = execution.state.transcript
    warm = execution._carry_media(_request(transcript))
    restored = decode_transcript(json.loads(json.dumps(encode_transcript(transcript))))
    cold = TurnExecution(execution.runner, (), execution.runtime, backend)
    fresh = cold._carry_media(_request(restored), restored)
    warm_paths = [img.workspace_path for img in _dispatch_media(warm, transcript)[0]]
    cold_paths = [img.workspace_path for img in _dispatch_media(fresh, restored)[0]]
    repo = WorkRepository(database)
    lease = await repo.acquire(env.access.conversation_id, env.access.generation)

    async def valid():
        assert await repo.valid(lease)

    control = WorkControl(repo, lease, "test", message_source(), valid, deployment=WorkDeployment())
    rebased = []
    for source in (transcript, restored):
        source.append(tool_media_observation("pending", (image("pending.png"),)))
        session = WorkSession(control, "result-test")
        session.transcript = source
        next_chain = TurnTranscript((ChatMessage("user", "next"),))
        await session.rebase_business(next_chain)
        rebased.append(
            [img.workspace_path for item in next_chain.request().messages for img in item.images]
        )
    m._write(
        f"occurrence-initial-{dialect}-{revoked}-{rebase}.json",
        {
            "warm": warm_paths,
            "cold": cold_paths,
            "rebased": rebased,
            "last": m._shorten(bodies[-1]),
        },
    )
    assert result.text == "done"
    assert transcript.entries()[: len(execution.initial_messages)] == execution.initial_messages
    assert transcript.request().matches_public(initial, with_trigger=True)
    assert warm_paths == (["fixed.png", "c.png"] if revoked else ["d.png", "e.png"])
    assert cold_paths == warm_paths
    assert fresh.messages == warm.messages
    assert fresh.continuation == warm.continuation
    assert rebased == [[*paths[-2:], "pending.png"]] * 2


async def test_old_checkpoint_without_source_never_uses_newer_same_pixels(database, tmp_path):
    from yuki.services.turn_execution import TurnExecution

    env = await m.loop_env(database, tmp_path)
    backend = m.ScreenshotBackend(env)
    models = m.executor(m.FakeLLMProvider(lambda _: "done"), m.ModelProtocol.CHAT_COMPLETIONS)
    try:
        execution = TurnExecution(
            m.AgentRunner(models, m.ConcurrencyManager()), (), m.runtime(env.config), backend
        )
        transcript = execution.state.transcript
        earlier = tool_media_observation("same", (image("lost.png"),))
        latest = tool_media_observation("same", (image("current.png"),))
        # A legacy checkpoint has a replay payload but no Host image records.
        checkpoint = _checkpoint(1, (_wire_observation(earlier),))
        transcript.accept(checkpoint)
        transcript.append(latest)
        supplied = execution._carry_media(_request(transcript))
        assert m.wire_images("chat_completions", {"messages": supplied.continuation.payload}) == []
        assert supplied.continuation_items == (latest,)
        assert _dispatch_media(supplied, transcript) == (
            latest.images,
            (latest.images[0].data_url,),
        )
        m._write(
            "occurrence-legacy.json",
            {
                "checked": latest.images[0].workspace_path,
                "withheld": supplied.continuation.payload[0]["content"],
            },
        )
        assert transcript.continuation == checkpoint
        assert _wire_observation(earlier) == transcript.continuation.payload[0]
    finally:
        await models.close()


@pytest.mark.parametrize("revoked", [False, True])
async def test_compact_prefix_uses_the_same_observation(database, tmp_path, revoked):
    from yuki.services.context_compaction import execution_compact_plan
    from yuki.services.turn_execution import TurnExecution

    env = await m.loop_env(database, tmp_path)
    env.config = replace(env.config, vision=replace(env.config.vision, max_frames_per_turn=1))
    backend = m.ScreenshotBackend(env)
    models = m.executor(m.FakeLLMProvider(lambda _: "done"), m.ModelProtocol.CHAT_COMPLETIONS)
    try:
        initial = (ChatMessage("user", "read"),)
        execution = TurnExecution(
            m.AgentRunner(models, m.ConcurrencyManager()), initial, m.runtime(env.config), backend
        )
        transcript = execution.state.transcript
        first = _checkpoint(1)
        transcript.accept(first)
        receipt = MediaResultText('{"ok":true}', (image("first.png"),))
        call = ToolCall("id", ToolFunction("view_file", "{}"))
        transcript.append_result(call.id, receipt)
        transcript.append_tool_media(((call.id, receipt),))
        observation = tool_media_observation(call.id, receipt.images)
        second = _checkpoint(
            2,
            (
                *first.payload,
                {"role": "tool", "tool_call_id": call.id, "content": str(receipt)},
                _wire_observation(observation),
            ),
        )
        # No room for the second paid response in the compact request.
        second.payload[-1]["reasoning_content"] = "a" * 1_000_000
        transcript.accept(second)
        other = ToolCall("task", ToolFunction("read_chat", "{}"))
        transcript.append_result(other.id, "text")
        if not revoked:
            transcript.append(tool_media_observation(other.id, (image("second.png"),)))
        full = execution._carry_media(_request(transcript))
        plan = execution_compact_plan(
            transcript,
            initial,
            full,
            input_budget=20000,
            prepare=lambda req: req,
            responses=tuple(ChatMessage("assistant", tool_calls=(c,)) for c in (call, other)),
        )
        assert plan.request.continuation == first
        assert observation in plan.request.continuation_items
        if revoked:
            failure = MediaSourceUnavailable({receipt.images[0]: "permission_changed"})
            withheld = execution._withheld_observations(failure)
            assert withheld
            execution.state.withheld_media.update(withheld)
        compact = execution._carry_media(plan.request, plan.transcript)
        carried = _dispatch_media(compact, plan.transcript)[0]
        notes = [x.content for x in compact.continuation_items if isinstance(x, ChatMessage)]
        m._write(
            f"occurrence-compact-{revoked}.json",
            {"sources": [img.workspace_path for img in carried], "notes": notes},
        )
        assert not carried
        assert ("permission_changed" if revoked else MEDIA_NOT_CARRIED) in notes[0]
        assert transcript.continuation == second
    finally:
        await models.close()


async def test_retry_after_admission_fails_without_resending(database, tmp_path):
    import httpx

    env = await m.loop_env(database, tmp_path)
    backend = m.ScreenshotBackend(env)
    paid = []
    attempts = []

    async def check(images, runtime):
        attempts.append([item.workspace_path for item in images])
        if len(attempts) > 1:
            raise MediaSourceUnavailable({images[0]: "permission_changed"})

    def transport(request):
        paid.append(json.loads(request.content))
        return httpx.Response(503, json={"error": {"message": "temporary unavailable"}})

    backend.validate_images = check
    observation = tool_media_observation("first", (image("a.png"),))
    async with httpx.AsyncClient(
        base_url="https://offline.invalid", transport=httpx.MockTransport(transport)
    ) as client:
        provider = m.OpenAICompatibleProvider(
            base_url="https://offline.invalid",
            api_key="synthetic",
            timeout_seconds=5,
            max_retries=1,
            client=client,
        )
        models = m.executor(provider, m.ModelProtocol.CHAT_COMPLETIONS)
        try:
            with pytest.raises(MediaSourceUnavailable) as error:
                await m.AgentRunner(models, m.ConcurrencyManager()).run(
                    (observation,), m.runtime(env.config), backend
                )
            assert error.value.after_admission
        finally:
            await models.close()
    assert attempts == [["a.png"], ["a.png"]] and len(paid) == 1
    m._write("occurrence-paid-retry.json", {"checks": attempts, "sent": len(paid)})
