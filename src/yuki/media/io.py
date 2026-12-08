"""Off-loop file operations that finish before their temporary original is removed."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


async def media_io[T](function: Callable[..., T], *args: object) -> T:
    """Finish a running file operation before its temporary original can be removed."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except BaseException:  # noqa: BLE001
            break
    if cancelled is not None:
        raise cancelled
    return task.result()


@asynccontextmanager
async def media_directory(prefix: str, *, dir: Path | None = None) -> AsyncIterator[Path]:
    """Create and release decoder originals off-loop, including cancelled creation."""
    owner: TemporaryDirectory[str] | None = None

    def create() -> str:
        nonlocal owner
        owner = TemporaryDirectory(prefix=prefix, dir=dir)
        return owner.name

    try:
        yield Path(await media_io(create))
    finally:
        if owner is not None:
            await media_io(owner.cleanup)
