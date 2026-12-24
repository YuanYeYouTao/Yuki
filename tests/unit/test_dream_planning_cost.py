"""Dream groups the closest facts first and never pays for a fact nothing resembles.

Unchanged incremental partitions need no pair work. Only pairs with a changed fact start a
group, so a new fact is grouped with the reviewed fact it repeats even when that fact also
neighbours another reviewed one.
"""

import random
from dataclasses import replace
from datetime import UTC, datetime
from itertools import combinations
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests.conftest import make_settings

from yuki.memory.dream.repository import DreamCandidate, DreamCandidateLoad
from yuki.memory.dream.service import DreamService
from yuki.memory.embedding.codec import Float32VectorCodec
from yuki.memory.embedding.models import EmbeddingVector
from yuki.memory.enums import (
    MemoryKind,
    MemoryScopeType,
    MemorySourceType,
    MemoryStatus,
    SelfMemoryVisibility,
)
from yuki.memory.models import MemoryFact


def planner_case():
    at = datetime(2026, 10, 20, tzinfo=UTC)
    candidates = tuple(
        DreamCandidate(
            fact=MemoryFact(
                id=identity,
                scope_type=MemoryScopeType.SELF,
                visibility_type=SelfMemoryVisibility.GLOBAL,
                kind=MemoryKind.FACT,
                memory_key=f"fact:{identity}",
                category="profile",
                content=f"fact {identity}",
                normalized_content=f"fact {identity}",
                importance=3,
                confidence=1,
                source_type=MemorySourceType.AUTOMATIC,
                status=MemoryStatus.ACTIVE,
                created_at=at,
                updated_at=at,
            ),
            bot_user_id="self",
            normalized_vector=EmbeddingVector(values=(1.0, 0.0), dimensions=2),
            signature=f"signature-{identity}",
        )
        for identity in range(1, 5)
    )
    planner = object.__new__(DreamService)
    planner._settings = make_settings("sqlite+aiosqlite:///:memory:")
    planner._codec = Float32VectorCodec()
    planner._repository = SimpleNamespace(
        checkpoint_map=AsyncMock(return_value={item.fact.id: item.signature for item in candidates})
    )
    return planner, DreamCandidateLoad(candidates, len(candidates), 0, 0)


async def test_incremental_clusters_skip_unchanged_facts_and_keep_changed_neighbors():
    planner, loaded = planner_case()
    clusters, isolated = await planner._clusters(loaded, incremental=True)
    assert clusters == isolated == ()
    full, _ = await planner._clusters(loaded, incremental=False)
    planner._repository.checkpoint_map.return_value.pop(1)
    incremental, isolated = await planner._clusters(loaded, incremental=True)
    assert incremental == full
    assert {item.fact.id for cluster in incremental for item in cluster} == {1, 2, 3, 4}
    assert isolated == ()


def test_groups_hold_the_closest_pairs_and_leave_out_only_what_has_to_wait():
    rng = random.Random(20261026)
    planner, original = planner_case()
    template = original.candidates[0]
    for case in range(120):
        count = rng.randrange(0, 16)
        candidates = tuple(
            replace(
                template,
                fact=template.fact.model_copy(update={"id": identity}),
                normalized_vector=Float32VectorCodec.normalize(
                    EmbeddingVector(
                        values=(1.0, 0.0)
                        if case % 5 == 0
                        else tuple(rng.uniform(-1, 1) for _ in range(2)),
                        dimensions=2,
                    )
                ),
                signature=f"signature-{identity}",
            )
            for identity in range(1, count + 1)
        )
        loaded = DreamCandidateLoad(candidates, count, 0, 0)
        threshold = (-1.0, 0.0, 0.8, 1.0)[case % 4]
        maximum = 2 + case % 5
        planner._settings = SimpleNamespace(
            memory_dream_similarity_threshold=threshold, memory_dream_max_cluster_size=maximum
        )
        checkpoints = {row.fact.id: row.signature for row in candidates if row.fact.id % 3}
        vectors = {row.fact.id: row.normalized_vector for row in candidates}
        close = {
            (left, right): score
            for left in vectors
            for right in vectors
            if left < right
            and (score := planner._codec.dot_normalized(vectors[left], vectors[right])) >= threshold
        }
        for incremental in (False, True):
            clusters, isolated = planner._cluster_candidates(
                loaded, checkpoints=checkpoints, incremental=incremental
            )
            groups = [tuple(row.fact.id for row in group) for group in clusters]
            changed = {i for i in vectors if not incremental or i not in checkpoints}
            grouped = [identity for group in groups for identity in group]
            assert len(grouped) == len(set(grouped))
            for group in groups:
                assert 2 <= len(group) <= maximum and changed.intersection(group)
                assert all(pair in close for pair in combinations(group, 2))
            wanted = [pair for pair in close if changed.intersection(pair)]
            strengths = [
                max(close[pair] for pair in combinations(group, 2) if pair in wanted)
                for group in groups
            ]
            assert strengths == sorted(strengths, reverse=True)
            assert not wanted or strengths[0] == max(close[pair] for pair in wanted)
            # Every similar pair with news in it was at least touched.
            assert all(set(pair).intersection(grouped) for pair in wanted)
            assert [row.fact.id for row in isolated] == sorted(
                changed - {identity for pair in wanted for identity in pair}
            )


def test_new_synonym_is_grouped_with_the_reviewed_fact_it_repeats():
    """Reviewed A·B 0.89, A·N 0.83, B·N 0.52 (threshold 0.70).

    D is a changed copy of N in another partition (kind): nothing there resembles it.
    """
    planner, original = planner_case()

    def row(identity, values, kind=MemoryKind.PREFERENCE):
        return replace(
            original.candidates[0],
            fact=original.candidates[0].fact.model_copy(update={"id": identity, "kind": kind}),
            normalized_vector=Float32VectorCodec.normalize(
                EmbeddingVector(values=values, dimensions=3)
            ),
            signature=f"signature-{identity}",
        )

    new = (1.0, -0.6, 0.3)
    loaded = DreamCandidateLoad(
        (
            row(1, (1.0, 0.0, 0.0)),
            row(2, (1.0, 0.5, 0.0)),
            row(3, new),
            row(4, new, MemoryKind.FACT),
        ),
        4,
        0,
        0,
    )

    def plan(incremental):
        clusters, isolated = planner._cluster_candidates(
            loaded, checkpoints={1: "signature-1", 2: "signature-2"}, incremental=incremental
        )
        return (
            [tuple(item.fact.id for item in group) for group in clusters],
            [item.fact.id for item in isolated],
        )

    assert plan(incremental=True) == ([(1, 3)], [4])
    # A is closer to B, so N waits for the next plan instead of taking a request alone.
    assert plan(incremental=False) == ([(1, 2)], [4])
