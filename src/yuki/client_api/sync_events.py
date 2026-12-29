"""Compare only invalidated projections. A replacement is always a complete current sync."""

import asyncio
from typing import Any

from yuki.persistence.commit_hints import AGENT_PROGRESS, WORK, Updates

type Payload = dict[str, Any]
type Frame = tuple[str, Payload]
_COLLECTIONS = (
    ("conversations", "conversation_id", "conversation"),
    ("works", "work_id", "work"),
    ("activity", "conversation_id", "activity"),
)


class Snapshot(dict[str, Any]):
    """The control audience is local metadata and never part of the serialized frame."""

    privileged: bool = False


class SharedSnapshot:
    """One authorized device. Share reads, never another subscriber's delivery position."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.generation = -1
        self.value = Snapshot()
        self.delta_key: tuple[Any, ...] = ()
        self.delta = Snapshot()


class StreamState:
    def __init__(self, snapshot: Snapshot) -> None:
        self.person = snapshot["person_id"]
        self.collections = {
            name: {item[key]: item for item in snapshot[name]} for name, key, _ in _COLLECTIONS
        }
        self.character = snapshot.get("character")
        self.computer = snapshot.get("computer_revision")

    def step_rows(self, updates: Updates) -> list[Payload]:
        """Use successful inserts and real timestamps only on a known root.

        A non-increasing time can already be in the last read, tie the previous
        maximum, or lower it. Recompute the affected root in each of those cases.
        """
        rows = []
        for identity, changes in updates.steps.items():
            if identity in updates.works:
                continue
            old = self.collections["works"].get(identity)
            if old is None:
                updates.works.add(identity)
                continue
            token = old["steps_token"]
            count, latest = token.split(":")
            size, maximum = int(count), float(latest)
            for change in changes:
                if change.updated <= maximum or (not size and not change.inserted):
                    updates.works.add(identity)
                    break
                size += int(change.inserted)
                maximum = change.updated
            else:
                rows.append({**old, "steps_token": f"{size}:{maximum}"})
        return rows

    def removed(self, updates: Updates, delta: Snapshot) -> bool:
        for name, key, affected in (
            ("works", "work_id", updates.works),
            ("conversations", "conversation_id", updates.entries),
        ):
            present = {item[key] for item in delta.get(name, ())}
            if any(i in self.collections[name] and i not in present for i in affected):
                return True
        return False

    def apply(self, snapshot: Snapshot, updates: Updates, *, full: bool) -> list[Frame]:
        changed: list[Frame] = []
        replace = snapshot["person_id"] != self.person
        self.person = snapshot["person_id"]
        if "computer_revision" in snapshot and self.computer != snapshot["computer_revision"]:
            self.computer = snapshot["computer_revision"]
            changed.append(("computer", {"revision": self.computer}))
        if "character" in snapshot and self.character != snapshot["character"]:
            self.character = snapshot["character"]
            changed.append(("character", self.character))
        for name, key, kind in _COLLECTIONS:
            old = self.collections[name]
            items = {item[key]: item for item in snapshot.get(name, ())}
            changed.extend((kind, value) for i, value in items.items() if old.get(i) != value)
            if full:
                replace |= not old.keys() <= items.keys()
                self.collections[name] = items
            else:
                old.update(items)
        frames = _hints(updates, changed, replace)
        frames.extend(changed)
        if replace:
            frames.append(("sync", {**snapshot, "replacement": True}))
        return frames


def _hints(updates: Updates, changed: list[Frame], replace: bool) -> list[Frame]:
    frames: list[Frame] = []
    if updates.receipts:
        frames.append(("receipts", {"areas": sorted(updates.receipts)}))
    progress = AGENT_PROGRESS in updates.refresh
    # A revision-stable budget, a child or a historical Work has no active-root frame.
    affected = updates.works | updates.details | updates.steps.keys()
    missing = affected - {data["work_id"] for kind, data in changed if kind == "work"}
    # A concrete frame can cover one unscoped change. It cannot account for
    # another writer (e.g. a device disappearing from me alongside a Work edit).
    mixed = updates.general > 1 or progress or affected or updates.entries or updates.computer
    if (
        updates.general
        and not replace
        and (mixed or all(kind == "activity" for kind, _ in changed))
    ):
        frames.append(("refresh", {}))
    elif progress and (missing or updates.refresh != {AGENT_PROGRESS}):
        frames.append(("refresh", {}))
    elif progress:
        frames.append(("refresh", {"scope": AGENT_PROGRESS}))
    elif missing and not replace:
        frames.append(("refresh", {"scope": WORK}))
    areas = sorted(updates.refresh - {AGENT_PROGRESS})
    if areas:
        frames.append(("refresh", {"areas": areas}))
    return frames
