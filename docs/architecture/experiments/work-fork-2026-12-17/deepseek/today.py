"""Rebuild the observed wake schedule with artificial content. No network."""

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from runpy import run_path

from yuki.domain.messages import ChatMessage
from yuki.runtime.work_layout import WakeLayout
from yuki.services.turn_transcript import initial_order

HERE = Path(__file__).parent
LAB = run_path(str(HERE.parents[1] / "work-frontier-2026-12-14" / "cases.py"))
OUT = Path("test-results/ds")


def digest(key):
    return hashlib.sha256(str(key).encode()).hexdigest()


def pad(key, length):
    """Vary Chinese text and ASCII references without using production content."""
    text = ""
    i = 0
    while len(text.encode()) < length:
        text += f"任务 {digest((key, i))[:14]} 已整理本轮观察，核对资料版本和后续进度。"
        i += 1
    return text.encode()[:length].decode(errors="ignore")


def block(value):
    return ChatMessage("user", "\n\n" + json.dumps(value, ensure_ascii=False) + "\n\n")


def receipt(key, version, size, template):
    obj = {
        **template,
        "effect_key": digest(key)[:32] + ":2:" + digest((key, 1))[:20],
        "work_id": digest("parent")[:32],
        "tool": "run_command",
        "pending": not key,
    }
    if size > 600:
        obj["details"] = {"state": "observed", "version": version, "refs": ""}
        length = size - len(json.dumps(obj))
        obj["details"]["refs"] = "".join(digest((key, version, n)) for n in range(12))[:length]
    else:
        obj["tool"] = "check_" + str(version)
        obj["effect_key"] += "k" * max(0, size - len(json.dumps(obj)))
    return obj


def compose(arm, previous, hint, public, fields, unread, runtime):
    if arm == "old":
        return (*public[:-1], runtime, unread, block(fields), public[-1]), {}, False
    fields = dict(fields)
    if arm in ("late", "anchor"):
        note = block({"kind": "work_judgment", "context_note": fields.pop("context_note")})
    layout = WakeLayout.resume(previous, hint)
    layout.fields = fields
    layout.pending = {fields["execution_evidence"][-1]["effect_key"]}
    layout.material = block(fields)
    host, n = layout.split((layout.material,))
    parts = tuple(replace(m, content="\n\n" + m.content + "\n\n") for m in host)
    if arm == "anchor":
        # Reuse the old cut while the note and everything ahead of it match.
        # On a replacement, insert the fresh note after the new settled batch.
        old = tuple(previous[offset + j] for j, offset in enumerate(hint.get("positions", ())))
        pos = hint.get("note_index", 0)
        if not old or old[pos] != note or old[:pos] != parts[:pos]:
            pos = n
        layout.hint["note_index"] = pos
        parts = (*parts[:pos], note, *parts[pos:])
        n += 1
    fork = layout.select(public, parts[:n])
    extra = (note,) if arm == "late" else ()
    if arm == "flat":
        fork = None
        layout.hint["positions"] = [len(public) - 1] * n
    hosts = (*parts[:n], *extra, unread, *parts[n:], runtime)
    return initial_order(public, hosts, (), fork), layout.hint, bool(fork)


def body(template, messages):
    return dict(
        template,
        instructions=messages[0].content,
        input=[{"role": m.role, "content": m.content} for m in messages[1:]],
    )


def generate(n):
    shape = json.loads((HERE / "shape.json").read_text())
    story = json.loads((OUT / "story.json").read_text())
    b = next(r["bodies"]["old"] for r in story if r["label"] == "A12")
    b["tools"].extend(
        dict(type="function", name=name, description=desc, parameters=params)
        for name, desc, params in LAB["declarations"]()[:13]
    )
    assert len(b["tools"]) == 33
    base = next(
        json.loads(m["content"])
        for m in b["input"]
        if m["content"].strip().startswith('{"kind": "work_current_material"')
    )
    template = base["execution_evidence"][0]
    system = ChatMessage("system", b["instructions"] + "\n" + LAB["fixed"]("shape", n))
    previous = {}
    arms = ("old", "fork", "late", "flat", "anchor")
    out = []
    note = execution = 0
    history = []
    for row in shape["rows"]:
        i = row["i"]
        if row["p"]:
            history = [ChatMessage("user", pad(("summary", i), 5225))]
        for j, size in enumerate(row["chat_bytes"]):
            role = "user" if i in (2, 3, 6) and j == 0 else "assistant"
            history.append(ChatMessage(role, pad(("chat", i, j), size + 70)))
        trigger = ChatMessage("user", pad(("wake", i), 506))
        public = (system, *history, trigger)
        if i == 1:
            warm = body(b, (*public[:-1], ChatMessage("user", "基线回合。")))
            out.append(
                dict(
                    label="seed",
                    session=0,
                    wake=False,
                    positioned=False,
                    bodies=dict.fromkeys(arms, warm),
                )
            )
        execution += row["e"]
        note += row["note_updates"]
        receipts = [receipt(*r, template) for r in row["receipts"]]
        receipts.append(receipt(0, 0, 885, template))
        fields = dict(
            kind="work_current_material",
            work_id=digest("parent")[:32],
            task_material={"execution_checkpoint": pad(("checkpoint", execution), 5809)},
            original_inputs=[],
            original_request={"text": pad("request", 1465)},
            context_note={"next_steps": [{"text": pad(("note", note), 1316)}]},
            execution_evidence=receipts,
            instruction=base["instruction"],
        )
        unread = block({"kind": "work_unobserved_tool_round", "details": pad(("unread", i), 548)})
        stamp = (datetime(2026, 12, 17, 22) + timedelta(minutes=i)).isoformat()
        runtime = ChatMessage(
            "user",
            "\n\n<runtime_context>\n"
            + json.dumps(
                dict(current_time=stamp, work_id=fields["work_id"], goal=pad("goal", 90)),
                ensure_ascii=False,
            )
            + "\n</runtime_context>\n\n",
        )
        bodies = {}
        for arm in arms:
            messages, hint, used = compose(
                arm, *previous.get(arm, ((), {})), public, fields, unread, runtime
            )
            previous[arm] = (messages, hint)
            if arm == "fork":
                positioned = used
            bodies[arm] = body(b, messages)
            text = "".join(m.content for m in messages)
            assert all(text.count(r["effect_key"]) == 1 for r in receipts)
            assert text.count(fields["context_note"]["next_steps"][0]["text"]) == 1
        out.append(
            dict(label=f"W{i:02d}", session=1, wake=True, positioned=positioned, bodies=bodies)
        )
    return out


if __name__ == "__main__":
    import sys

    plan = generate(int(sys.argv[1]))
    (OUT / "today.json").write_text(json.dumps(plan, ensure_ascii=False))
    print(len(plan), sum(r["positioned"] for r in plan))
