"""Read-only trace of Work wake activations (model_invocations only).

Prints one JSON document with aggregates and per-wake numeric rows. No chat,
memory or request text is read; IDs are truncated prefixes.
"""

import collections
import datetime
import itertools
import json
import sqlite3
import sys

GAP = float(sys.argv[1]) if len(sys.argv) > 1 else 300.0
SINCE = "2026-11-18"
c = sqlite3.connect("file:/app/data/yuki.db?mode=ro", uri=True)


def ts(value):
    return datetime.datetime.fromisoformat(value)


rows = [
    dict(
        id=r[0],
        t=ts(r[1]),
        prof=r[2],
        kind=r[3],
        turn=r[4],
        chain=r[5],
        conv=r[6] or "",
        prompt=r[7] or 0,
        cached=r[8] or 0,
        comp=r[9] or 0,
        lat=r[10] or 0.0,
        ok=r[11],
        write=r[12] or 0,
    )
    for r in c.execute(
        """select id, created_at, profile_id, request_kind, runtime_turn_id, request_chain_id,
        canonical_conversation_id, prompt_tokens, cached_prompt_tokens, completion_tokens,
        latency_seconds, success, cache_creation_input_tokens
        from model_invocations where task='chat_agent' and created_at >= ?
        and request_kind in ('main','execution_compact','public_compact') order by id""",
        (SINCE,),
    )
]
by_chain = collections.defaultdict(list)
for r in rows:
    by_chain[r["chain"]].append(r)
first_of_chain = {chain: items[0] for chain, items in by_chain.items()}

# Lineage: a chain whose first request follows a compact (E/P) on another chain of
# the same conversation within 120 s continues that compact's activation.
compacts = [r for r in rows if r["kind"] != "main"]
parent = {}
for chain, first in first_of_chain.items():
    best = None
    for e in compacts:
        if (
            e["conv"] == first["conv"]
            and e["chain"] != chain
            and 0 <= (first["t"] - e["t"]).total_seconds() <= 120
        ):
            if best is None or e["t"] > best["t"]:
                best = e
    if best is not None:
        parent[chain] = best["chain"]


def root(chain):
    seen = set()
    while chain in parent and chain not in seen:
        seen.add(chain)
        chain = parent[chain]
    return chain


lineage = collections.defaultdict(list)
for r in rows:
    lineage[root(r["chain"])].append(r)


# Hit ratio by gap to the previous request on the same chain (Main only).
def bucket(seconds):
    for limit, name in ((300, "<5m"), (1800, "5-30m"), (3600, "30-60m"), (43200, "1-12h")):
        if seconds < limit:
            return name
    return ">12h"


hit = collections.defaultdict(lambda: [0, 0, 0])
for items in by_chain.values():
    for prev, cur in itertools.pairwise(items):
        if cur["kind"] != "main" or not cur["prompt"]:
            continue
        key = (cur["prof"], bucket((cur["t"] - prev["t"]).total_seconds()))
        hit[key][0] += 1
        hit[key][1] += cur["prompt"]
        hit[key][2] += cur["cached"]

# User-turn first requests: hit ratio by gap to the previous request of the same
# conversation (any chain): what a request starting from the current public
# composition gets.
conv_rows = collections.defaultdict(list)
for r in rows:
    conv_rows[r["conv"]].append(r)
fresh = collections.defaultdict(lambda: [0, 0, 0])
for items in conv_rows.values():
    for prev, cur in itertools.pairwise(items):
        if cur["kind"] != "main" or not cur["prompt"] or first_of_chain[cur["chain"]] is not cur:
            continue
        if cur["chain"] in parent:
            continue
        key = (cur["prof"], bucket((cur["t"] - prev["t"]).total_seconds()))
        fresh[key][0] += 1
        fresh[key][1] += cur["prompt"]
        fresh[key][2] += cur["cached"]

wakes = []
activations = collections.Counter()
for key, items in lineage.items():
    segments = [[items[0]]]
    for prev, cur in itertools.pairwise(items):
        if (cur["t"] - prev["t"]).total_seconds() > GAP:
            segments.append([cur])
        else:
            segments[-1].append(cur)
    for index, seg in enumerate(segments):
        start = seg[0]
        activations[("wake" if index else "first", start["turn"] is None)] += 1
        if index == 0:
            continue
        before = segments[index - 1][-1]
        # Current public composition proxy: the latest user-turn first request
        # (a request that starts a new chain from the current composition).
        proxy = None
        for r in conv_rows[start["conv"]]:
            if r["t"] >= start["t"]:
                break
            if (
                r["turn"] is not None
                and r["kind"] == "main"
                and first_of_chain[r["chain"]] is r
                and r["chain"] not in parent
            ):
                proxy = r
        last_conv = None
        for r in conv_rows[start["conv"]]:
            if r["t"] >= start["t"]:
                break
            last_conv = r
        mains = [r for r in seg if r["kind"] == "main"]
        es = [r for r in seg if r["kind"] == "execution_compact"]
        ps = [r for r in seg if r["kind"] == "public_compact"]
        after_e = None
        if es:
            later = [r for r in seg if r["t"] > es[0]["t"] and r["kind"] == "main"]
            after_e = later[0] if later else None
        wakes.append(
            dict(
                day=start["t"].strftime("%m-%d"),
                prof=start["prof"],
                conv=start["conv"][:6],
                lineage=key[:8],
                null_turn=start["turn"] is None,
                gap_s=round((start["t"] - before["t"]).total_seconds()),
                gap_conv_s=round((start["t"] - last_conv["t"]).total_seconds())
                if last_conv
                else None,
                prev_last_prompt=before["prompt"],
                first_prompt=start["prompt"],
                first_cached=start["cached"],
                first_write=start["write"],
                mains=len(mains),
                e=len(es),
                p=len(ps),
                prompt=sum(r["prompt"] for r in seg),
                cached=sum(r["cached"] for r in seg),
                write=sum(r["write"] for r in seg),
                comp=sum(r["comp"] for r in seg),
                lat=round(sum(r["lat"] for r in seg), 1),
                e_prompt=sum(r["prompt"] for r in es),
                e_cached=sum(r["cached"] for r in es),
                e_comp=sum(r["comp"] for r in es),
                e_lat=round(sum(r["lat"] for r in es), 1),
                e_index=[seg.index(r) for r in es],
                after_e_prompt=after_e["prompt"] if after_e else None,
                after_e_cached=after_e["cached"] if after_e else None,
                composition_proxy=proxy["prompt"] if proxy else None,
                composition_proxy_age_s=round((start["t"] - proxy["t"]).total_seconds())
                if proxy
                else None,
                chain_first_prompt=by_chain[start["chain"]][0]["prompt"],
                chain_age_s=round((start["t"] - by_chain[start["chain"]][0]["t"]).total_seconds()),
                seq=[
                    [
                        {"main": "M", "execution_compact": "E", "public_compact": "P"}[r["kind"]],
                        r["prompt"],
                        r["cached"],
                        r["write"],
                        r["comp"],
                        round(r["lat"], 1),
                    ]
                    for r in seg
                ],
            )
        )

print(
    json.dumps(
        {
            "window": [SINCE, max(r["t"] for r in rows).isoformat()],
            "gap_threshold_s": GAP,
            "requests": len(rows),
            "activations": {
                f"{k[0]}|{'null_turn' if k[1] else 'turn'}": v for k, v in activations.items()
            },
            "same_chain_hit_by_gap": {f"{k[0]}|{k[1]}": v for k, v in sorted(hit.items())},
            "new_chain_hit_by_conversation_gap": {
                f"{k[0]}|{k[1]}": v for k, v in sorted(fresh.items())
            },
            "wakes": wakes,
        },
        ensure_ascii=False,
    )
)
