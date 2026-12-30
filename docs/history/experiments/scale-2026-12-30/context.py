"""Offline comparison of public rendering on the same synthetic captures. See context.md."""

import hashlib
import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from statistics import median

from old_prompt_history import PromptHistorySource as Original

from yuki.conversation.frozen_fragments import FrozenFragments
from yuki.conversation.projections import ProjectionSnapshot
from yuki.conversation.prompt_history import PromptHistorySource
from yuki.domain.conversations import ScopeType
from yuki.persistence.repository_records import EventRecord


def rows(n, alternating=False):
    return tuple(
        EventRecord(
            i,
            "bot",
            None,
            ScopeType.PRIVATE,
            "s" + str(i % 2 if alternating else 1),
            "inbound",
            "msg",
            "",
            (),
            datetime(2026, 11, 6, tzinfo=UTC) + timedelta(milliseconds=i),
            platform="app",
            canonical_conversation_id="C",
            author_kind="person",
            author_person_id="p" + str(i % 2 if alternating else 1),
        )
        for i in range(1, n + 1)
    )


class Observe(list):
    copied = 0

    def __getitem__(self, key):
        z = super().__getitem__(key)
        if type(key) is slice:
            Observe.copied += len(z)
        return z


def prepare(rs, compact=False, g=1):
    proj = (
        ProjectionSnapshot(
            "epoch",
            1,
            g,
            "ctx",
            FrozenFragments.load([]),
            "compact",
            0,
            selected_summary_kind="compact",
        )
        if compact
        else None
    )
    out = []
    for cls in (Original, PromptHistorySource):
        s = cls(
            ("isolated", g),
            projection=proj,
            self_name="Yuki",
            timezone="Asia/Shanghai",
            after_event_id=0,
        )
        s.extend(rs, through_event_id=rs[-1].id if rs else 0)
        out.append(s)
    return (*out, rs, compact, g)


def verify(pair, data, through, trigger, label):
    kwargs = dict(through_event_id=through, current_event_id=trigger)
    old, s, rs, compact, g = pair
    prior = tuple(map(tuple, s._groups))
    gold = old.render(data, **kwargs)
    candidate = s.render(data, **kwargs)
    # Only a later outbound after a compact may have contaminated the old view.
    stale = gold != candidate
    if stale:
        assert compact and any(r.id > through and r.direction == "outbound" for r in rs)
        stable = prepare(tuple(r for r in rs if r.id <= through), compact, g)[0]
        gold = stable.render(data, **kwargs)
    assert gold == candidate, (label, gold, candidate)
    assert prior == tuple(map(tuple, s._groups))
    return hashlib.sha256(repr(candidate).encode()).digest(), stale


def compare():
    counter = stale = 0
    digest = hashlib.sha256()
    for scenario in (
        "empty",
        "same",
        "invisible",
        "alternating",
        "merge",
        "crossday",
        "time",
        "outbound",
        "replies",
        "gaps",
        "generation",
    ):
        rs = rows(11, scenario == "alternating")
        if scenario == "empty":
            rs = ()
        if scenario == "invisible":
            rs = tuple(replace(r, content="" if r.id % 3 else "msg") for r in rs)
        if scenario == "merge":
            rs = tuple(
                replace(
                    r,
                    author_person_id="b" if r.id in {3, 7} else "a",
                    sender_user_id="b" if r.id in {3, 7} else "a",
                    sender_nickname="same",
                )
                for r in rs
            )
        if scenario == "crossday":
            rs = tuple(
                replace(
                    r,
                    occurred_at=datetime(2026, 11, 7, 15, 59, 56, tzinfo=UTC)
                    + timedelta(seconds=r.id),
                )
                for r in rs
            )
        if scenario == "time":
            rs = tuple(
                replace(r, occurred_at=datetime(2026, 11, 7, tzinfo=UTC) + timedelta(seconds=j))
                for r, j in zip(
                    rs, (0, 1, 296, 299, 300, 301, 302, 595, 596, 595, 1000), strict=True
                )
            )
        if scenario == "outbound":
            rs = tuple(
                replace(r, direction="outbound" if r.id in {2, 5, 6, 7} else "inbound") for r in rs
            )
        if scenario == "replies":
            rs = tuple(replace(r, caused_by_event_id=1 if r.id in {3, 4, 6} else None) for r in rs)
        if scenario == "gaps":
            rs = tuple(replace(r, id=r.id**2) for r in rs)
        for compact in [False, True]:
            tmp = prepare(rs, compact)
            instances = [tmp]
            if scenario == "generation":
                rs2 = tuple(
                    replace(r, author_person_id="z", content="new generation: " + r.content)
                    for r in rs
                )
                instances = [tmp, prepare(rs2, compact, 2), tmp]
            for k, s in enumerate(instances):
                records = s[2]
                triggers = [None, 666, *(r.id for r in records)]
                for through in [0, *(r.id for r in records)]:
                    captured = tuple(r for r in records if r.id <= through)
                    for trigger in triggers:
                        for subset in (
                            captured,
                            captured[-1:],
                            captured[::2],
                            captured[:2] + captured[3:],
                            captured[::-1],
                        ):
                            label = (scenario, through, trigger, compact, k)
                            output, changed = verify(s, subset, through, trigger, label)
                            digest.update(output)
                            stale += changed
                            counter += 1
    return dict(cases=counter, resolved_earlier_snapshot=stale, matched_digest=digest.hexdigest())


def speed(n, kind):
    rs = rows(n + 1, kind == "alternate")
    s = prepare(rs)
    through = n
    trigger = n if kind == "trigger" else (n // 2 if kind == "middle" else None)
    fresh = rs[n - 1 : n] if kind == "one" else rs[:n]
    args = dict(through_event_id=through, current_event_id=trigger)
    digest, changed = verify(s, fresh, through, trigger, kind)
    assert not changed
    timings = [[], []]
    for i in range(5):
        for j in (i % 2, 1 - i % 2):
            t = time.perf_counter_ns()
            s[j].render(fresh, **args)
            timings[j].append((time.perf_counter_ns() - t) / 1e6)
    counts = []
    for source in s[:2]:
        source._groups = [Observe(g) for g in source._groups]
        Observe.copied = 0
        out = source.render(fresh, **args)
        assert hashlib.sha256(repr(out).encode()).digest() == digest
        counts.append(Observe.copied)
    return dict(
        case=kind,
        n=n,
        render_ms=[round(median(t), 5) for t in timings],
        ids_sliced=counts,
        digest=digest.hex()[:10],
    )


if __name__ == "__main__":
    print(json.dumps(compare()), flush=True)
    for n in (128, 512, 1024, 2048, 4096):
        for kind in ("all", "alternate", "one", "trigger", "middle"):
            print(json.dumps(speed(n, kind)), flush=True)
