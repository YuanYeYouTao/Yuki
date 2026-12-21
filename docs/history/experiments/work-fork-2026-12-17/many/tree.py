"""Replay trace-3root.json through simcore and describe the prefix tree per layout.

python3 tree.py test-results/work-three-root-trace/trace-3root.json > tree.txt ;
writes tree.json next to the trace.

Granularity: "chunk" (default) uses the 256-character cumulative-prefix sub-items, which
approximates DeepSeek's token-level match; "item" matches whole wire items only and is a
lower bound. Costs are in miss-token units (miss + rho * hit), scored = the 23 trace wakes.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from simcore import DEEPSEEK_FLASH, Item, Provider

ARMS = ("old", "flat", "fork")


def sequences(trace, arm, granularity):
    table = trace["items"]
    for row in trace["requests"]:
        keys = row["arms"][arm]
        if granularity == "item":
            items = [Item(k, table[k]["tokens"]) for k in keys]
        else:
            items = [Item(c, n) for k in keys for c, n in table[k]["chunks"]]
        yield row, items


def run(trace, arm, granularity="chunk", **params):
    provider = Provider(**{**DEEPSEEK_FLASH, **params})
    rows = []
    for row, items in sequences(trace, arm, granularity):
        usage = provider.send(items, row["t"])
        rows.append((row, usage))
    return provider, rows


def totals(rows, provider, scored_only=True):
    pick = [(r, u) for r, u in rows if r["scored"] or not scored_only]
    inp = sum(u.input for _, u in pick)
    hit = sum(u.hit for _, u in pick)
    cost = sum(provider.cost(u) for _, u in pick)
    return {"n": len(pick), "input": inp, "hit": hit, "miss": inp - hit,
            "hit_pct": round(100 * hit / inp, 2), "cost": round(cost)}


class Tree:
    """Annotated trie: who wrote each node, who read through it, branch segments."""

    def __init__(self):
        self.root = {"kids": {}, "writer": None, "tokens": 0}
        self.segments = []  # one per request that wrote new nodes

    def insert(self, index, items):
        node, depth, cum = self.root, 0, 0
        path_readers = []
        for item in items:
            nxt = node["kids"].get(item.key)
            if nxt is None:
                break
            node = nxt
            depth += 1
            cum += item.tokens
            path_readers.append(node)
        matched = {"depth": depth, "tokens": cum,
                   "writer": node["writer"], "last": node.get("last")}
        # credit reads to the segments that wrote the matched nodes
        for n in path_readers:
            seg = n.get("segment")
            if seg is not None and seg["writer"] != index:
                seg["read_tokens_by"].setdefault(index, 0)
                seg["read_tokens_by"][index] += n["own"]
        for n in path_readers:
            n["last"] = index
        if depth < len(items):
            seg = {"writer": index, "parent_writer": node["writer"], "start_depth": depth,
                   "start_tokens": cum, "items": len(items) - depth,
                   "tokens": sum(i.tokens for i in items[depth:]), "read_tokens_by": {}}
            self.segments.append(seg)
            for item in items[depth:]:
                cum += item.tokens
                child = {"kids": {}, "writer": index, "tokens": cum, "own": item.tokens,
                         "segment": seg, "last": index}
                node["kids"][item.key] = child
                node = child
        return matched


def tree_report(trace, arm, granularity="chunk"):
    tree = Tree()
    per_request = []
    for row, items in sequences(trace, arm, granularity):
        m = tree.insert(row["index"], items)
        per_request.append({
            "index": row["index"], "label": row["label"], "kind": row["kind"],
            "scored": row["scored"], "input": sum(i.tokens for i in items),
            "lcp_tokens": m["tokens"], "lcp_depth": m["depth"],
            "lcp_written_by": m["writer"], "lcp_last_read_by": m["last"],
        })
    segs = []
    for seg in tree.segments:
        reused = max(seg["read_tokens_by"].values(), default=0)
        segs.append({**seg, "read_tokens_by": seg["read_tokens_by"],
                     "max_reuse_tokens": reused,
                     "readers": sorted(seg["read_tokens_by"])})
    return per_request, segs


def label_of(trace):
    return {r["index"]: r["label"] for r in trace["requests"]}


def main():
    path = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent / "trace-3root.json")
    trace = json.loads(path.read_text())
    labels = label_of(trace)
    out = {"granularity": {}, "sensitivity": {}, "tree": {}, "per_wake": {}}
    print("# 1. Scored 23 wakes, DEEPSEEK_FLASH (block 128, any boundary, no ttl)")
    for granularity in ("chunk", "item"):
        out["granularity"][granularity] = {}
        for arm in ARMS:
            provider, rows = run(trace, arm, granularity)
            t = totals(rows, provider)
            a = totals(rows, provider, scored_only=False)
            out["granularity"][granularity][arm] = {"scored": t, "all": a}
            print(granularity, arm, "scored", t, "| all requests", a)
    base = out["granularity"]["chunk"]
    for arm in ("flat", "fork"):
        for ref in ("old", "flat"):
            if arm == ref:
                continue
            saving = 1 - base[arm]["scored"]["cost"] / base[ref]["scored"]["cost"]
            print(f"chunk {arm} vs {ref}: scored cost saving {100 * saving:.2f}%")

    print("\n# 2. Per wake (chunk, DEEPSEEK_FLASH): input / hit per arm, fork positions")
    per = {}
    for arm in ARMS:
        provider, rows = run(trace, arm, "chunk")
        per[arm] = {r["label"]: (u.input, u.hit, provider.cost(u)) for r, u in rows if r["scored"]}
    fork_pos = {r["label"]: r["fork_positions"] for r in trace["requests"] if r["scored"]}
    for label in per["fork"]:
        cells = "  ".join(f"{arm}:{per[arm][label][0]}/{per[arm][label][1]}" for arm in ARMS)
        d = per["fork"][label][2] - per["flat"][label][2]
        print(f"{label:4} {cells}  fork-flat cost {d:+.0f}  positions {fork_pos[label]}")
    out["per_wake"] = per

    print("\n# 3. Sensitivity of scored cost (chunk)")
    variants = {
        "flash": {},
        "block64": {"block": 64},
        "boundary_only": {"boundary_only": True},
        "ttl1800": {"ttl": 1800},
        "ttl600": {"ttl": 600},
        "ttl300": {"ttl": 300},
        "siblings4": {"siblings": 4},
    }
    for name, params in variants.items():
        row = {}
        for arm in ARMS:
            provider, rows = run(trace, arm, "chunk", **params)
            row[arm] = totals(rows, provider)
        out["sensitivity"][name] = row
        o, f, k = (row[a]["cost"] for a in ARMS)
        print(f"{name:14} old {o:>8} flat {f:>8} fork {k:>8}  fork/old {100*(1-k/o):6.2f}%  "
              f"fork/flat {100*(1-k/f):6.2f}%  hit% {row['old']['hit_pct']}/"
              f"{row['flat']['hit_pct']}/{row['fork']['hit_pct']}")

    print("\n# 4. Prefix tree per layout (chunk granularity, no ttl, unlimited branches)")
    print("A branch = the new path segment a request writes below its longest matched node.")
    print("cross = read by a request of a different activation label; same = only its own")
    print("activation's continuation requests read it; never = no later request read it.")
    for arm in ARMS:
        per_request, segs = tree_report(trace, arm, "chunk")
        by_kind = {}
        for s in segs:
            w = labels[s["writer"]]
            row = next(r for r in per_request if r["index"] == s["writer"])
            kind = ("wake_first" if row["scored"] else
                    "other_request")
            cross = max((t for i, t in s["read_tokens_by"].items() if labels[i] != w), default=0)
            same = max((t for i, t in s["read_tokens_by"].items() if labels[i] == w), default=0)
            s["cross_reuse_tokens"], s["same_reuse_tokens"] = cross, same
            b = by_kind.setdefault(kind, {"branches": 0, "cross_read": 0, "same_only": 0,
                                          "never": 0, "tokens": 0, "cross_tokens": 0,
                                          "unused_cross_tokens": 0})
            b["branches"] += 1
            b["tokens"] += s["tokens"]
            b["cross_tokens"] += cross
            b["unused_cross_tokens"] += s["tokens"] - cross
            if cross:
                b["cross_read"] += 1
            elif same:
                b["same_only"] += 1
            else:
                b["never"] += 1
        print(f"\n[{arm}] " + "; ".join(f"{k}: {v}" for k, v in by_kind.items()))
        for r in per_request:
            if not r["scored"]:
                continue
            src = r["lcp_written_by"]
            last = r["lcp_last_read_by"]
            print(f"  {r['label']:4} lcp {r['lcp_tokens']:>6}/{r['input']:<6} branches off node "
                  f"written by {labels.get(src, 'root')}#{src} (last passed by "
                  f"{labels.get(last, '-')}#{last})")
        print("  branches written by the 23 scored wake first requests:")
        for s in segs:
            row = next(r for r in per_request if r["index"] == s["writer"])
            if not row["scored"]:
                continue
            readers = sorted(
                {labels[i] for i in s["read_tokens_by"] if labels[i] != labels[s["writer"]]}
            )
            print(
                f"    {labels[s['writer']]:4} at {s['start_tokens']:>6} below "
                f"{labels.get(s['parent_writer'], 'root'):7} writes {s['tokens']:>5}; "
                f"later wakes reuse {s['cross_reuse_tokens']:>5} "
                f"({', '.join(readers) or 'none'})"
            )
        out["tree"][arm] = {"per_request": per_request, "segments": segs, "summary": by_kind}
    print("\n# 5. Where each scored wake first diverges from its own root's previous wake")
    print("(item level; the item kind at the first difference, per arm)")
    table = trace["items"]
    causes = {}
    for arm in ARMS:
        previous = {}
        counter = {}
        line = []
        for row in trace["requests"]:
            if not row["wake_first"]:
                continue
            keys = row["arms"][arm]
            root = row["label"][0]
            old = previous.get(root)
            previous[root] = keys
            if old is None or not row["scored"]:
                continue
            i = next(
                (j for j, (a, b) in enumerate(zip(old, keys, strict=False)) if a != b),
                min(len(old), len(keys)),
            )
            kind = table[keys[i]]["kind"] if i < len(keys) else "end"
            counter[kind] = counter.get(kind, 0) + 1
            line.append(f"{row['label']}:{kind}")
        causes[arm] = counter
        print(f"[{arm}] {counter}")
        print("   " + " ".join(line))
    out["divergence"] = causes
    (path.parent / "tree.json").write_text(json.dumps(out, ensure_ascii=False, default=str) + "\n")


if __name__ == "__main__":
    main()
