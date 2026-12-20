"""Offline fixture only. One scheduler execution, several serializations, no live tools."""

import asyncio
import json
import tempfile
from dataclasses import replace
from pathlib import Path

from tests.integration.test_work_wake_cache_layout_e2e import (
    Serializer,
    Story,
    _captures,
    _material_message,
    _parts,
    _story,
    _variant,
)

from yuki.domain.messages import ReasoningEffort

OUT = Path("test-results/ds")


def original(parts):
    for name, m in parts:
        if name == "material":
            fields = json.loads(m.content)
            fields["instruction"] = fields["instruction"].split("笔记和摘要是当时的判断")[0]
            if fields.get("context_note"):
                fields["context_note"].pop("saved_at", None)
            fields["task_material"].pop("execution_checkpoint_input_prepared_at", None)
            m = _material_message(m, fields)
        yield m


async def test_capture(database, tmp_path, monkeypatch):
    s = Story(database, tmp_path, "deepseek", monkeypatch)
    await s.open()
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        s.sandbox.socket = Path(folder) / "manager.sock"
        async with await asyncio.start_unix_server(s.manager, str(s.sandbox.socket)):
            try:
                await _story(s)
            finally:
                await s.close()
    serializer = Serializer("deepseek")
    plans = []
    sessions = {}
    for c in _captures(s, {v: k for k, v in s.roots.items()}):
        req = c["request"]
        assert req.continuation is None and not req.native_tools
        old = tuple(original(c["parts"]))
        clock = tuple(original(_variant("a2", c, None, {})))
        flat = tuple(m for _, m in _parts(s.layouts[req.request_chain_id]))
        bodies = {}
        for arm, messages in (
            ("old", old),
            ("clock", clock),
            ("public", flat),
            ("fork", req.messages),
        ):
            updated = replace(
                req,
                messages=messages,
                model="deepseek-flash",
                max_output_tokens=32,
                reasoning_effort=ReasoningEffort.LOW,
                thinking_enabled=True,
            )
            b = serializer.adapter._build_payload(updated)
            assert all(x["type"] == "function" for x in b["tools"])
            assert all(isinstance(x["content"], str) for x in b["input"])
            if arm == "fork":
                assert b["input"] == c["body"]["input"]
            bodies[arm] = b
        sessions.setdefault(req.provider_session_id, len(sessions))
        plans.append(
            dict(
                label=c["label"],
                wake=c["wake"],
                session=sessions[req.provider_session_id],
                positioned=bool(c["fork"]),
                bodies=bodies,
            )
        )
    await serializer.client.aclose()
    assert sum(plan["wake"] for plan in plans) == 22
    await asyncio.to_thread(_write, plans)


def _write(plans):
    OUT.mkdir(exist_ok=True, parents=True)
    (OUT / "story.json").write_text(json.dumps(plans, ensure_ascii=False))
