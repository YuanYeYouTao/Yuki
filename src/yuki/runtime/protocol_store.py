"""Immutable private protocol objects beside the runtime database.

Only a small manifest is published under the Work lease. Objects are written
before that transaction; orphan objects are safe to retain until maintenance.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from functools import partial
from itertools import islice
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from yuki.admin.models import WorkStorageRuntimeConfig
from yuki.domain.messages import ChatMessage, FunctionCallOutput
from yuki.execution_trace.phases import timed_lock
from yuki.persistence.database import Database
from yuki.runtime.protocol_schema import objects, refs, usage
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_schema_v1 import work

_GC_BRANCH_ROWS = 64  # Each of the two branches selects at most this many candidates per pass.
#: An unowned object younger than this is kept (a Work may re-publish it).
GC_GRACE_SECONDS = 86400.0
_GC_FILE_SECONDS = 0.1  # Yield after the current filesystem operation completes.
FileIdentity = tuple[int, int, int, int, int]
RenderingHints = tuple[bool, tuple[int, int] | None]
StoredSnapshot = tuple[dict[str, Any], str, int]


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")


def _same_json(left: Any, right: Any) -> bool:
    """Opaque JSON preserves key order, numeric kinds and the sign of zero."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return len(left) == len(right) and all(
            _same_json(k, other) and _same_json(v, value)
            for (k, v), (other, value) in zip(left.items(), right.items(), strict=True)
        )
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(
            _same_json(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, float):
        return float.hex(left) == float.hex(right)
    return bool(left == right)


async def _finish_thread[T](call: Callable[..., T], *args: Any) -> T:
    """Cancellation must not release a file fence while its worker still runs."""
    worker = asyncio.create_task(asyncio.to_thread(call, *args))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError as original:
        # A second cancellation must not let an unfinished unlink escape the lock.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:  # noqa: BLE001
                break  # Retrieve the worker failure below without replacing cancellation.
        try:
            worker.result()
        except Exception as cleanup:  # noqa: BLE001
            original.add_note(f"protocol_thread_cleanup_failed:{type(cleanup).__name__}")
        raise


@dataclass(slots=True)
class _ProtocolDirectory:
    """One database's protocol directory state, shared by every store in this process."""

    storage_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    gc_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    gc_iterator: Iterator[Path] | None = None
    memory_root: Path | None = None


# Every store opened on one Database shares its locks, GC cursor and in-memory root.
_directories: WeakKeyDictionary[Database, _ProtocolDirectory] = WeakKeyDictionary()


class ProtocolStore:
    def __init__(
        self,
        database: Database,
        *,
        policy: WorkStorageRuntimeConfig | None = None,
        policy_source: Callable[[], Awaitable[WorkStorageRuntimeConfig]] | None = None,
    ) -> None:
        self.database = database
        self.policy = policy or WorkStorageRuntimeConfig()
        self._policy_source = policy_source
        self.prepared_sizes: dict[str, int] = {}
        self._prepared_sources: dict[str, Callable[[], bytes]] = {}
        self._identities: dict[str, FileIdentity] = {}
        self._records: WeakKeyDictionary[
            ChatMessage | FunctionCallOutput, dict[RenderingHints, tuple[str, int]]
        ] = WeakKeyDictionary()
        self._observations: list[StoredSnapshot] = []
        self._continuation: list[StoredSnapshot] = []
        directory = _directories.get(database)
        if directory is None:
            directory = _directories[database] = _ProtocolDirectory()
        self._directory = directory
        self._lock = directory.storage_lock
        self._gc_lock = directory.gc_lock
        database_path = make_url(database.url).database
        if not database_path or database_path == ":memory:":
            if directory.memory_root is None:
                directory.memory_root = Path(tempfile.mkdtemp(prefix="yuki-protocol-"))
            self.root = directory.memory_root
        else:
            self.root = Path(database_path).resolve().parent / "work-protocol"

    async def refresh_policy(self) -> None:
        """Resolve one global snapshot before file preparation, never per object/write."""
        if self._policy_source is not None:
            self.policy = await self._policy_source()

    def _path(self, digest: str) -> Path:
        if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
            raise ValueError("invalid_protocol_reference")
        return self.root / digest[:2] / digest[2:]

    async def put(self, value: Any) -> str:
        return await self.put_bytes(_json_bytes(value))

    async def put_bytes(self, content: bytes) -> str:
        digest = hashlib.sha256(content).hexdigest()
        if digest not in self.prepared_sizes:
            async with timed_lock(self._lock, "protocol"):
                await _finish_thread(self._publish, digest, content)
        self.prepared_sizes[digest] = len(content)
        self._prepared_sources[digest] = lambda: content
        return digest

    async def put_record(self, record: ChatMessage | FunctionCallOutput) -> str | None:
        """Leave mutable and media-bearing records for journal externalization."""
        if not self.cacheable_record(record):
            return None
        # Weak keys use message equality, which ignores these serialization hints.
        hints: RenderingHints = (
            (record.cache_breakpoint, record.chat_span)
            if isinstance(record, ChatMessage)
            else (False, None)
        )
        variants = self._records.setdefault(record, {})
        if hints in variants:
            digest, size = variants[hints]
            self.prepared_sizes[digest] = size
        else:
            digest = await self.put(self._encoded_record(record))
            size = self.prepared_sizes[digest]
            variants[hints] = (digest, size)
        self._prepared_sources[digest] = lambda: _json_bytes(self._encoded_record(record))
        return digest

    @staticmethod
    def _encoded_record(record: ChatMessage | FunctionCallOutput) -> dict[str, Any]:
        encoded = {
            "kind": "message" if isinstance(record, ChatMessage) else "result",
            "value": (value := asdict(record)),
        }
        # Older readers ignore the hint beside the message.
        if (span := value.pop("chat_span", None)) is not None:
            encoded["chat_span"] = span
        return encoded

    @staticmethod
    def cacheable_record(record: ChatMessage | FunctionCallOutput) -> bool:
        values: tuple[str | None, ...]
        if isinstance(record, FunctionCallOutput):
            values = (record.call_id, record.output)
        else:
            if record.response_item is not None or record.images:
                return False
            values = (
                record.role,
                record.content,
                record.tool_call_id,
                record.reasoning_content,
                *(
                    value
                    for call in record.tool_calls
                    for value in (call.id, call.type, call.function.name, call.function.arguments)
                ),
            )
        return not any(value is not None and value.startswith("data:image/") for value in values)

    @staticmethod
    def _identity(path: Path) -> FileIdentity:
        info = path.stat()
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def _verify(self, digest: str) -> FileIdentity:
        target = self._path(digest)
        identity = self._identity(target)
        if self._identities.get(digest) != identity:
            content = target.read_bytes()
            if hashlib.sha256(content).hexdigest() != digest or self._identity(target) != identity:
                raise ValueError("work_protocol_object_corrupt")
        self._identities[digest] = identity
        return identity

    def _verify_prepared(self, digests: tuple[str, ...]) -> None:
        verified = {}
        for digest in digests:
            try:
                identity = self._verify(digest)
            except FileNotFoundError:
                source = self._prepared_sources.get(digest)
                if source is None:
                    raise ValueError("work_protocol_object_missing_source") from None
                content = source()
                if hashlib.sha256(content).hexdigest() != digest:
                    raise ValueError("work_protocol_object_corrupt") from None
                self._publish(digest, content)
                identity = self._verify(digest)
            if identity[2] != self.prepared_sizes[digest]:
                raise ValueError("work_protocol_object_corrupt")
            verified[digest] = identity
        # Retain exactly this publication's file identities. A fixed-size LRU
        # evicts every unchanged prefix entry when a full scan exceeds its size.
        self._identities = verified

    def _publish(self, digest: str, content: bytes) -> None:
        target = self._path(digest)
        if target.exists():
            self._verify(digest)
            return
        if len(content) > self.policy.object_max_bytes:
            raise ValueError("work_protocol_object_capacity")
        target.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(target.parent).free < len(content) + self.policy.disk_reserve_bytes:
            raise ValueError("work_protocol_storage_capacity")
        descriptor, temporary = tempfile.mkstemp(prefix=".publishing-", dir=target.parent)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
        self._verify(digest)

    async def get(self, digest: str) -> Any:
        return json.loads(await self.get_bytes(digest))

    async def get_bytes(self, digest: str) -> bytes:
        return await asyncio.to_thread(self._read_bytes, digest)

    def _read_bytes(self, digest: str) -> bytes:
        content = self._path(digest).read_bytes()
        if hashlib.sha256(content).hexdigest() != digest:
            raise ValueError("work_protocol_object_corrupt")
        return content

    def _reuse(self, stored: StoredSnapshot) -> None:
        snapshot, digest, size = stored
        self.prepared_sizes[digest] = size
        self._prepared_sources[digest] = partial(_json_bytes, snapshot)

    async def _snapshot(self, value: dict[str, Any]) -> StoredSnapshot:
        snapshot = deepcopy(value)
        digest = await self.put(snapshot)
        return snapshot, digest, self.prepared_sizes[digest]

    async def _observation_refs(self, values: list[dict[str, Any]]) -> list[str]:
        """Reuse only equal Host observations, never the provider's opaque transcript.

        Pairing adds results to an earlier response in place. Keep a detached copy of
        each published value, bounded by the last manifest. Strings share storage.
        Reused files still pass through verified_files under the same GC fence.
        """
        current = []
        for index, value in enumerate(values):
            if index < len(self._observations) and self._observations[index][0] == value:
                stored = self._observations[index]
                self._reuse(stored)
            else:
                stored = await self._snapshot(value)
            current.append(stored)
        self._observations = current
        return [digest for _, digest, _ in current]

    async def _continuation_refs(self, value: dict[str, Any] | None) -> str | list[str] | None:
        """Keep equal whole segments and write the changed suffix as one object."""
        if not value or not isinstance(value["payload"], (list, tuple)) or not value["payload"]:
            self._continuation.clear()
            return await self.put(value) if value else None
        payload = value["payload"]
        if isinstance(payload, tuple):
            payload = list(payload)
        # The first segment owns the ordered wrapper, including all media
        # sources. Later segments carry just the next contiguous payload.
        wrapper = value
        current = []
        start = 0
        for stored in self._continuation:
            snapshot = stored[0]
            end = start + len(snapshot["payload"])
            if not _same_json(snapshot, {**wrapper, "payload": payload[start:end]}):
                break
            self._reuse(stored)
            current.append(stored)
            start = end
            wrapper = {}
        if start < len(payload):
            current.append(await self._snapshot({**wrapper, "payload": payload[start:]}))
        self._continuation = current
        return current[0][1] if len(current) == 1 else [digest for _, digest, _ in current]

    async def manifest(
        self,
        payload: dict[str, Any],
        *,
        refresh_policy: bool = True,
        item_digests: tuple[str | None, ...] = (),
    ) -> dict[str, Any]:
        if refresh_policy:
            await self.refresh_policy()
        transcript = dict(payload["transcript"])
        transcript["items"] = [
            item_digests[index]
            if item_digests and item_digests[index] is not None
            else await self.put(item)
            for index, item in enumerate(transcript["items"])
        ]
        transcript["continuation"] = await self._continuation_refs(transcript["continuation"])
        metadata = dict(payload["metadata"])
        progress = dict(metadata.get("progress", {}))
        if "model_observations" in progress:
            progress["model_observation_refs"] = await self._observation_refs(
                progress.pop("model_observations")
            )
            metadata["progress"] = progress
        else:
            self._observations.clear()
        pending_ref = await self.put(payload["pending"])
        metadata_ref = await self.put(metadata)
        manifest = {
            "format": "protocol_objects_v1",
            "transcript": transcript,
            "pending_ref": pending_ref,
            "metadata_ref": metadata_ref,
            "file_media": payload.get("file_media", []),
        }
        # The transcript already records its ordered references. Only index
        # additional dependencies hidden behind the metadata object.
        indirect = await self._indirect_refs(progress)
        direct = self._direct_refs(manifest) if indirect else set()
        manifest["indirect_refs"] = [d for d in dict.fromkeys(indirect) if d not in direct]
        return manifest

    async def reads(self, manifest: dict[str, Any]) -> set[str]:
        """Objects read by this journal. Media blobs retain their own owners."""
        if manifest.get("format") != "protocol_objects_v1":
            return set()  # An inline journal reads no protocol object.
        if "held" in manifest:
            return set(manifest["held"])
        found = self._direct_refs(manifest)
        if "indirect_refs" in manifest:
            found.update(manifest["indirect_refs"])
        else:
            metadata = await self.get(manifest["metadata_ref"])
            found.update(await self._indirect_refs(metadata.get("progress", {})))
        return found

    @staticmethod
    def _direct_refs(manifest: dict[str, Any]) -> set[str]:
        transcript = manifest["transcript"]
        found = {
            *transcript["items"],
            manifest["pending_ref"],
            manifest["metadata_ref"],
        }
        continuation = transcript["continuation"]
        if isinstance(continuation, list):
            found.update(continuation)
        elif continuation:
            found.add(continuation)
        return found

    async def _indirect_refs(self, progress: dict[str, Any]) -> list[str]:
        found = list(progress.get("model_observation_refs", ()))
        previous = (progress.get("context_compaction") or {}).get("previous_protocol_ref")
        if previous:
            # An unfinished compaction can still restore the chain it replaces.
            found.append(previous)
            found.extend(sorted(await self.reads(await self.get(previous))))
        return found

    async def hydrate(self, manifest: dict[str, Any]) -> dict[str, Any]:
        if manifest.get("format") != "protocol_objects_v1":
            return manifest  # Existing journals migrate on their next paired save.
        payload, self._continuation = await _finish_thread(self._hydrate, manifest)
        return payload

    def _hydrate(self, manifest: dict[str, Any]) -> tuple[dict[str, Any], list[StoredSnapshot]]:
        # One manifest can contain the same file at several logical positions.
        # Keep occurrences independent and verify afresh on the next restore.
        decoded: dict[str, tuple[Any, int]] = {}

        def read(digest: str) -> Any:
            if digest in decoded:
                return deepcopy(decoded[digest][0])
            data = self._read_bytes(digest)
            value = json.loads(data)
            decoded[digest] = value, len(data)
            return value

        transcript = dict(manifest["transcript"])
        transcript["items"] = [read(digest) for digest in transcript["items"]]
        segments: list[StoredSnapshot] = []
        continuation = transcript["continuation"]
        if continuation is not None:
            digests = continuation if isinstance(continuation, list) else [continuation]
            first, *rest = map(read, digests)
            transcript["continuation"] = first
            parts = (first, *rest)
            if rest:
                transcript["continuation"] = {
                    **first,
                    "payload": [item for part in parts for item in part["payload"]],
                }
            if isinstance(first["payload"], list) and first["payload"]:
                # Reuse the original file boundaries after a restart. Combining
                # them could turn an unchanged prefix into an oversized object.
                segments = [
                    (deepcopy(part), digest, decoded[digest][1])
                    for part, digest in zip(parts, digests, strict=True)
                ]
        metadata = read(manifest["metadata_ref"])
        pending = read(manifest["pending_ref"])
        progress = metadata.get("progress", {})
        if "model_observation_refs" in progress:
            progress["model_observations"] = [
                read(digest) for digest in progress.pop("model_observation_refs")
            ]
        return {
            "transcript": transcript,
            "pending": pending,
            "metadata": metadata,
            "file_media": manifest.get("file_media", []),
        }, segments

    @asynccontextmanager
    async def verified_files(
        self, required: set[str] | None = None
    ) -> AsyncIterator[tuple[str, ...]]:
        """Hold the GC fence from file verification through the publisher's commit."""
        async with timed_lock(self._lock, "protocol"):
            published = False
            try:
                # Failed saves can leave preparations unrelated to the next
                # journal. Publish only what its original reader can reach.
                digests = tuple(d for d in self.prepared_sizes if required is None or d in required)
                if digests:
                    await _finish_thread(self._verify_prepared, digests)
                yield digests
                published = True
            finally:
                # Extra protocol objects may be prepared outside this manifest
                # (e.g. the pre-compaction chain). Retain their bounded metadata
                # after failure, but never keep transient encoded bytes for retries.
                if published:
                    self.prepared_sizes.clear()
                self._prepared_sources.clear()

    async def prepare_refs(
        self, reader: AsyncSession, work_id: str, digests: tuple[str, ...]
    ) -> tuple[dict[str, Any], ...]:
        """Read existing owners on the publisher's snapshot under verified_files."""
        owned: set[str] = set()
        for offset in range(0, len(digests), 256):
            owned.update(
                await reader.scalars(
                    select(refs.c.sha256).where(
                        refs.c.work_id == work_id,
                        refs.c.sha256.in_(digests[offset : offset + 256]),
                    )
                )
            )
        return tuple(
            {"sha256": digest, "byte_size": self.prepared_sizes[digest]}
            for digest in digests
            if digest not in owned
        )

    @asynccontextmanager
    async def publication(self, work_id: str) -> AsyncIterator[tuple[dict[str, Any], ...]]:
        """Prepare bounded rows before acquiring SQLite's writer fence."""
        async with self.verified_files() as digests:
            if digests:
                async with self.database.read_session() as reader:
                    prepared = await self.prepare_refs(reader, work_id, digests)
                yield prepared
            else:
                yield ()

    @staticmethod
    async def _can_own_refs(session: AsyncSession, work_id: str) -> bool:
        """Whether ``work_id`` can still resume and retain ``runtime_protocol_refs``.

        Matches ``protocol_refs_closed_work`` and worker archival:
        ``cancelled`` Works, ``completed`` root Works and archived workers have no
        journal reader; ``failed``, active Works and unarchived completed workers
        stay resumable.
        """
        state = await session.scalar(select(work.c.state).where(work.c.id == work_id))
        if state is None or state == "cancelled":
            return False
        if state != "completed":
            return True
        return (
            await session.scalar(
                select(children.c.work_id).where(
                    children.c.work_id == work_id,
                    children.c.archived_at.is_(None),
                )
            )
            is not None
        )

    async def publish_refs(
        self, session: AsyncSession, work_id: str, prepared: tuple[dict[str, Any], ...]
    ) -> None:
        """Batch metadata/ref CAS under the journal's original Work lease.

        When ``work_id`` can no longer resume (e.g. a late receipt or in-flight
        save finishing after cancellation), newly written files are still
        registered in ``runtime_protocol_objects`` without adding
        ``runtime_protocol_refs``, so existing GC reclaims them and the caller's
        receipt commit is not blocked by storage capacity.
        """
        if not prepared:
            return
        owns_refs = await self._can_own_refs(session, work_id)
        added_objects = False
        for offset in range(0, len(prepared), 128):
            batch = prepared[offset : offset + 128]
            digests = tuple(item["sha256"] for item in batch)
            published_at = time.time()
            added = {
                digest: size
                for digest, size in await session.execute(
                    insert(objects)
                    .values(prepared_at=published_at)
                    .on_conflict_do_nothing()
                    .returning(objects.c.sha256, objects.c.byte_size),
                    batch,
                )
            }
            if owns_refs and any(size > self.policy.object_max_bytes for size in added.values()):
                raise ValueError("work_protocol_object_capacity")
            added_objects = added_objects or bool(added)
            if not owns_refs:
                continue
            # Only an existing object can carry an earlier GC claim. A fresh row
            # already has this publication time and the schema's live default.
            reused = [digest for digest in digests if digest not in added]
            if reused:
                await session.execute(
                    update(objects)
                    .where(objects.c.sha256.in_(reused))
                    .values(prepared_at=published_at, deleting=False)
                )
            await session.execute(
                insert(refs).on_conflict_do_nothing(),
                [{"work_id": work_id, "sha256": digest} for digest in digests],
            )
        if owns_refs and added_objects:
            used = await session.scalar(select(usage.c.byte_size).where(usage.c.id == 1))
            if used is None or used > self.policy.total_max_bytes:
                raise ValueError("work_protocol_storage_capacity")

    @staticmethod
    async def release_refs(session: AsyncSession, work_id: str, digests: tuple[str, ...]) -> None:
        """Drop this Work's refs that its current journal no longer holds; GC collects the rest."""
        for offset in range(0, len(digests), 256):
            await session.execute(
                delete(refs).where(
                    refs.c.work_id == work_id,
                    refs.c.sha256.in_(digests[offset : offset + 256]),
                )
            )

    def _orphan_candidates(self, cutoff: float) -> list[dict[str, Any]]:
        iterator = self._directory.gc_iterator
        if iterator is None:
            iterator = self._directory.gc_iterator = self.root.glob("*/*")
        candidates = list(islice(iterator, 128))
        if len(candidates) < 128:
            self._directory.gc_iterator = None
        result = []
        for path in candidates:
            digest = path.parent.name + path.name
            try:
                if self._path(digest) != path:
                    continue
                info = path.stat()
                if info.st_mtime < cutoff and path.is_file():
                    result.append(
                        {
                            "sha256": digest,
                            "byte_size": info.st_size,
                            "prepared_at": info.st_mtime,
                            "deleting": True,
                        }
                    )
            except (OSError, ValueError):
                continue
        return result

    async def _gc_page(
        self, deleting: bool, cutoff: float, unowned: ColumnElement[bool]
    ) -> list[dict[str, Any]]:
        """Select unowned candidates directly; owned rows never fill a page.

        Owned rows of resumable Work can sort before every unowned one, so a page
        of all metadata could stay owned forever. Each pass starts from the oldest
        candidate again; nothing in memory has to survive a restart.
        """
        conditions = [objects.c.deleting.is_(deleting), unowned]
        if not deleting:
            conditions.append(objects.c.prepared_at < cutoff)
        async with self.database.read_session() as reader:
            return [
                dict(row)
                for row in (
                    await reader.execute(
                        select(objects)
                        .where(*conditions)
                        .order_by(objects.c.prepared_at, objects.c.sha256)
                        .limit(_GC_BRANCH_ROWS)
                    )
                ).mappings()
            ]

    def _unlink_objects(self, selected: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The caller holds only the file fence; finish a current unlink before yielding."""
        removed = []
        started = time.monotonic()
        for row in selected:
            digest = row["sha256"]
            succeeded = False
            try:
                identity = self._verify(digest)
                if identity[2] == row["byte_size"]:
                    self._path(digest).unlink()
                    succeeded = True
            except FileNotFoundError:
                succeeded = True  # A prior unlink may have finished before its acknowledgement.
            except (OSError, ValueError):
                pass
            if succeeded:
                self._identities.pop(digest, None)
                removed.append(row)
            if time.monotonic() - started >= _GC_FILE_SECONDS:
                break
        return removed

    async def cleanup(self, *, grace_seconds: float = GC_GRACE_SECONDS) -> int:
        """CAS deletion barriers, briefly fence files, then batch durable acknowledgement."""
        async with self._gc_lock:
            cutoff = time.time() - grace_seconds
            # Directory discovery is bounded and cannot authorize a later unlink.
            orphans = await _finish_thread(self._orphan_candidates, cutoff)
            if orphans:
                async with self.database.read_session() as reader:
                    registered = set(
                        await reader.scalars(
                            select(objects.c.sha256).where(
                                objects.c.sha256.in_(tuple(item["sha256"] for item in orphans)),
                            )
                        )
                    )
                orphaned = [item for item in orphans if item["sha256"] not in registered]
                if orphaned:
                    async with self.database.immediate_session() as writer:
                        current_cutoff = time.time() - grace_seconds
                        still_expired = [
                            item for item in orphaned if item["prepared_at"] < current_cutoff
                        ]
                        if still_expired:
                            await writer.execute(
                                insert(objects).on_conflict_do_nothing(), still_expired
                            )
            unowned = ~select(refs.c.sha256).where(refs.c.sha256 == objects.c.sha256).exists()
            candidates = [
                *await self._gc_page(True, cutoff, unowned),
                *await self._gc_page(False, cutoff, unowned),
            ]
            if not candidates:
                return 0
            frozen = or_(
                *(
                    and_(
                        objects.c.sha256 == row["sha256"],
                        objects.c.prepared_at == row["prepared_at"],
                        objects.c.byte_size == row["byte_size"],
                        objects.c.deleting.is_(row["deleting"]),
                    )
                    for row in candidates
                )
            )
            async with self.database.immediate_session() as writer:
                current_cutoff = time.time() - grace_seconds
                selected = list(
                    (
                        await writer.execute(
                            update(objects)
                            .where(
                                frozen,
                                unowned,
                                or_(
                                    objects.c.deleting.is_(True),
                                    objects.c.prepared_at < current_cutoff,
                                ),
                            )
                            .values(deleting=True)
                            .returning(objects)
                        )
                    ).mappings()
                )
            if not selected:
                return 0
            # Never await SQLite's writer while holding the GC file fence.
            async with timed_lock(self._lock, "protocol"):
                frozen_selected = or_(
                    *(
                        and_(
                            objects.c.sha256 == row["sha256"],
                            objects.c.prepared_at == row["prepared_at"],
                            objects.c.byte_size == row["byte_size"],
                        )
                        for row in selected
                    )
                )
                async with self.database.read_session() as reader:
                    selected = list(
                        (
                            await reader.execute(
                                select(objects).where(
                                    frozen_selected, objects.c.deleting.is_(True), unowned
                                )
                            )
                        ).mappings()
                    )
                removed = await _finish_thread(
                    self._unlink_objects, [dict(row) for row in selected]
                )
            if not removed:
                return 0
            frozen_removed = or_(
                *(
                    and_(
                        objects.c.sha256 == row["sha256"],
                        objects.c.prepared_at == row["prepared_at"],
                        objects.c.byte_size == row["byte_size"],
                    )
                    for row in removed
                )
            )
            async with self.database.immediate_session() as writer:
                deleted = list(
                    await writer.scalars(
                        delete(objects)
                        .where(frozen_removed, objects.c.deleting.is_(True), unowned)
                        .returning(objects.c.sha256)
                    )
                )
            return len(deleted)


async def usage_bytes(reader: AsyncSession) -> int:
    """Registered protocol bytes (owned and unowned), from the singleton counter."""
    return int(await reader.scalar(select(usage.c.byte_size).where(usage.c.id == 1)) or 0)


async def failed_holders(reader: AsyncSession, limit: int) -> dict[str, Any]:
    """Failed Works that still own protocol bytes, most held first (watchdog, read-only).

    ``held_bytes`` is every object a Work references; ``exclusive_bytes`` only those no
    other Work references, and ``failed_only_bytes`` every object referenced by failed
    Works alone. The last two are estimates of what giving up recovery could reclaim
    at this moment: shared refs, the GC grace period and later references decide.
    Reads ``(state, updated)``, the refs primary key and ``ix_protocol_refs_digest``.
    """
    other = refs.alias("other_ref")
    sole = ~(
        select(other.c.sha256)
        .where(other.c.sha256 == refs.c.sha256, other.c.work_id != refs.c.work_id)
        .exists()
    )
    held = (
        select(
            refs.c.work_id,
            func.sum(objects.c.byte_size).label("held_bytes"),
            func.sum(case((sole, objects.c.byte_size), else_=0)).label("exclusive_bytes"),
        )
        .join(objects, objects.c.sha256 == refs.c.sha256)
        .join(work, work.c.id == refs.c.work_id)
        .where(work.c.state == "failed")
        .group_by(refs.c.work_id)
        .subquery()
    )
    rows = (
        await reader.execute(
            select(
                held.c.work_id,
                held.c.held_bytes,
                held.c.exclusive_bytes,
                work.c.parent_work_id,
                work.c.revision,
                work.c.conversation_id,
                work.c.reason,
                work.c.updated,
                work.c.model_requests,
                func.json_extract(work.c.source_json, "$.origin").label("origin"),
                func.json_extract(work.c.source_json, "$.owner").label("owner"),
            )
            .join(work, work.c.id == held.c.work_id)
            .order_by(held.c.held_bytes.desc(), held.c.exclusive_bytes.desc(), held.c.work_id)
            .limit(limit)
        )
    ).mappings()
    holders = [dict(row) for row in rows]
    total = int(await reader.scalar(select(func.count()).select_from(held)) or 0)
    failed_digests = (
        select(refs.c.sha256)
        .join(work, work.c.id == refs.c.work_id)
        .where(work.c.state == "failed")
        .distinct()
        .subquery()
    )
    live = (
        select(other.c.sha256)
        .join(work, work.c.id == other.c.work_id)
        .where(other.c.sha256 == objects.c.sha256, work.c.state != "failed")
        .exists()
    )
    failed_only = await reader.scalar(
        select(func.coalesce(func.sum(objects.c.byte_size), 0))
        .join(failed_digests, failed_digests.c.sha256 == objects.c.sha256)
        .where(~live)
    )
    return {"holders": holders, "total": total, "failed_only_bytes": int(failed_only or 0)}
