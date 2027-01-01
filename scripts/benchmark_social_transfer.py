"""Offline OneBot file handoff. Compare Python allocations with identical original bytes."""

import asyncio
import gc
import hashlib
import json
import time
import tracemalloc
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from yuki.adapters.onebot.social import OneBotSocialOperations
from yuki.gateway.social import TransportMedia, TransportMessage, TransportTarget
from yuki.media.io import media_io
from yuki.workspace.store import WorkspaceStore


class LocalGateway:
    """Read the handed-off file without a second file-sized allocation."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.digest: str | None = None

    async def call_api(self, action: str, **params: str) -> dict[str, str]:
        assert action == "upload_group_file"
        with (self.root / Path(params["file"]).name).open("rb") as received:
            self.digest = hashlib.file_digest(received, "sha256").hexdigest()
        return {"file_id": "fixture"}


async def measure(mib: int) -> list[dict[str, object]]:
    samples = []
    with TemporaryDirectory() as name:
        root = await media_io(Path(name).resolve)
        store = WorkspaceStore(root / "store")
        with TemporaryFile() as original:
            original.write(bytes(range(256)) * (mib * 4096 + 1))
            original.flush()
            artifact = store.snapshot(original.fileno(), "file.dat")
        handoff = root / "handoff"
        adapter = OneBotSocialOperations(handoff, "/transfer")
        for read in (store.read_bytes, store.open_verified_blob):
            bot = LocalGateway(handoff)
            gc.collect()
            tracemalloc.start()
            started = time.perf_counter()
            with ExitStack() as resources:
                _, data = await media_io(read, artifact["artifact_id"])
                if not isinstance(data, bytes):
                    resources.enter_context(data)
                await adapter.send(
                    bot,
                    TransportTarget("space", "20001"),
                    TransportMessage(
                        media=TransportMedia("file", data, "file.dat", "application/octet-stream")
                    ),
                )
            elapsed = time.perf_counter() - started
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            del data
            assert bot.digest == artifact["sha256"] and not any(handoff.iterdir())
            samples.append(
                dict(
                    method=read.__name__,
                    bytes=artifact["size"],
                    seconds=elapsed,
                    peak_python_bytes=peak,
                    sha_matched=True,
                    remaining_handoffs=0,
                )
            )
    return samples


async def main() -> None:
    await measure(0)  # initialize workers and the event loop before recording
    print(json.dumps([row for size in (1, 8, 32) for row in await measure(size)], indent=2))


if __name__ == "__main__":
    asyncio.run(main())
