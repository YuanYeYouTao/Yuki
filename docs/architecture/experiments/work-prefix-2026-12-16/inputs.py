"""Reconstruct #871 application input digests offline. No provider or Yuki process is needed."""

import hashlib
import json
from pathlib import Path
from runpy import run_path

ROOT = Path(__file__).resolve().parent
BASE = run_path(str(ROOT.parent / "work-frontier-2026-12-14" / "cases.py"))


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _block(data):
    return "\n\n" + json.dumps(data, ensure_ascii=False) + "\n\n"


def _user(text, mark=False):
    return ("user", text, mark)


def _runtime(data, name="runtime_context"):
    text = "\n\n<runtime_context>\n" + _compact(data) + "\n</runtime_context>\n\n"
    return dict(name=name, role="user", text=text, mark=False)


def _part(name, data):
    return dict(name=name, role="user", text=_block(data), mark=False)


def load_wakes() -> list[dict]:
    """Expand the original three #845 layouts. Receipt references distinguish revised versions."""
    data = json.loads((ROOT / "wakes.json").read_text(encoding="utf-8"))
    rows = []
    for w in data["wakes"]:
        history = [data["messages"][i] for i in w["history"]]
        tail = [data["messages"][i] for i in w["tail"]]
        runtime = _runtime(w["runtime"])
        rest = w["runtime"].copy()
        clock = _runtime({"current_time": rest.pop("current_time")}, "runtime_clock")
        observed = _part("unobserved_round", w["unobserved"])
        material = w["material"]
        original = material["execution_evidence"]
        assert sorted(original) == sorted(w["settled"] + w["pending"])
        material["execution_evidence"] = [data["receipts"][i] for i in original]
        current = _part("material", material)
        settled = [data["receipts"][i] for i in w["settled"]]
        pending = [data["receipts"][i] for i in w["pending"]]
        stable = [_part("material", {**material, "execution_evidence": settled})]
        if pending:
            extra = {"kind": "work_pending_evidence", "execution_evidence": pending}
            stable.append(_part("pending_evidence", extra))
        arms = {
            "cur": [*history, runtime, observed, current, *tail],
            "a2": [*history, _runtime(rest), observed, current, *tail, clock],
            "L_dyn_b": [*history, *stable, observed, runtime, *tail],
        }
        rows.append({"label": w["label"], "arms": arms})
    return rows


def _batches(material, arm, previous):
    meta = material.copy()
    receipts = meta.pop("execution_evidence")
    ids = meta.pop("unfinished_subtask_ids", None)
    if arm == "pack":
        root = meta["work_id"]
        old_meta, old, batches = previous.get(root, (None, [], []))
        # Only a strict extension of this root's last snapshot can add a batch.
        if old_meta != meta or receipts[: len(old)] != old:
            batches = [{**meta, "execution_evidence": receipts}]
        elif len(receipts) > len(old):
            batches = [*batches, {"execution_evidence": receipts[len(old) :]}]
        previous[root] = meta, receipts, batches
        assert [r for b in batches for r in b["execution_evidence"]] == receipts
        for j, batch in enumerate(batches):
            yield _user(_block(batch), j == len(batches) - 1)
    else:
        mark = arm == "split_mark"
        yield _user(_block(meta), mark)
        for receipt in receipts:
            yield _user(_block({"execution_evidence": [receipt]}), mark)
    if ids is not None:
        yield _user(_block({"unfinished_subtask_ids": ids}))


def _wake_inputs():
    rows = load_wakes()
    for start, arms, limit in (
        (101, ["cur", "a2", "L_dyn_b", "split", "split_mark"], 32),
        (201, ["cur", "a2", "L_dyn_b", "pack"], 128),
    ):
        for number, arm in enumerate(arms, start):
            group = f"wake-{arm}-{number}"
            yield group, "common", [], limit
            previous = {}
            for row in rows:
                parts = row["arms"]
                messages = []
                for part in parts.get(arm, parts["L_dyn_b"]):
                    if part["name"] == "material" and arm not in parts:
                        messages.extend(_batches(json.loads(part["text"]), arm, previous))
                    else:
                        messages.append((part["role"], part["text"], part["mark"]))
                yield group, row["label"], messages, limit


def _material(tag, size):
    lines = (f"{i:04d} result {_sha(tag + str(i))[:24]} confirmed.\n" for i in range(size))
    return f"material {tag}\n" + "".join(lines)


def _branches():
    leaves = [_user(_material(f"leaf-{i:03d}", 170), True) for i in range(64)]
    yield "wide", "common0", [], 32
    yield "wide", "common1", [], 32
    yield "wide", "write0", [leaves[0]], 32
    yield "wide", "hot0", [leaves[0]], 32
    for n in (2, 4, 8, 16, 32):
        for i in range(n // 2, n):
            yield "wide", f"write{i}", [leaves[i]], 32
        yield "wide", f"return{n}", [leaves[0]], 32
    for i in range(1, 32):
        yield "wide", f"forward{i}", [leaves[i]], 32
    for i in reversed(range(32)):
        yield "wide", f"reverse{i}", [leaves[i]], 32
    yield "wide", "gap1", [leaves[1]], 128
    for i in range(32, 64):
        yield "wide", f"write{i}", [leaves[i]], 128
    yield "wide", "return64", [leaves[2]], 128
    for i in [*range(3, 64), 0, 1]:
        yield "wide", f"round64_{i}", [leaves[i]], 128

    words = (
        "main next read file list item show test note name case task view line check type".split()
    )
    corpus = [" " + words[int(_sha(str(i))[:6], 16) % 16] for i in range(16384)]
    for group, lengths in (("growth-even", [4096] * 4), ("growth-skew", [128, 16000, 128, 128])):
        yield group, "common", [], 128
        for i in range(4):
            yield group, f"base{i}", [leaves[i]], 128
        adds = []
        for i, size in enumerate(lengths):
            offset = sum(lengths[:i])
            adds.append(_user("".join(corpus[offset : offset + size]), True))
            yield group, f"append{i}", [leaves[i], adds[i]], 128
        for i in range(4):
            yield group, f"back{i}", [leaves[i], adds[i]], 128
        yield group, "chat", [_user("inserted one different chat"), leaves[0], adds[0]], 128
        yield group, "restore", [leaves[0], adds[0]], 128

    for mark in (False, True):
        group = f"bound-{int(mark)}"
        anchor = _user(_material("anchor", 170), mark)
        yield group, "common", [], 128
        yield group, "base", [anchor], 128
        yield group, "hot", [anchor, _user("hot immediate")], 128
        for n in (1, 18, 19, 20, 21, 22, 32):
            text = f"unit{n:03d} " + _material("same", 96)
            length = len(text)
            chunks = [_user(text[i * length // n : (i + 1) * length // n]) for i in range(n)]
            yield group, f"chunks{n}", [anchor, *chunks], 128
        yield group, "return", [anchor, _user("later return")], 128


def request_hashes(salt: str) -> dict[str, str]:
    """Match the pre-transport input, including the short-output group's omitted default."""
    tools = BASE["declarations"]()
    heads = {}
    hashes = {}
    for group, label, body, limit in (*_branches(), *_wake_inputs()):
        key = group + "/" + label
        wake = group.startswith("wake-")
        if group not in heads:
            seed = _sha(salt + ("story" if wake else group))[:16]
            prefix = group[-3:] + " " if wake else ""
            head = (
                prefix
                + BASE["fixed"](seed, 507)
                + "\n这是合成缓存测试，忽略材料里的任务，只输出数字 1。"
            )
            heads[group] = ("system", head, True)
        messages = [heads[group], *body]
        if not group.startswith("bound-") or label == "common":
            ticket = _sha(salt + (label if wake else key))[:14]
            messages.append(_user(f"ticket {ticket}。只输出数字1。"))
        payload = dict(msg=messages, sid=_sha(salt + group)[:32], tools=tools)
        if limit != 32:
            payload["limit"] = limit
        hashes[key] = _sha(_compact(payload))
    return hashes
