"""Read both generations of immutable protocol manifests in an isolated directory."""

import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from yuki.persistence.database import Database
from yuki.runtime.protocol_store import ProtocolStore


def old_store(root):
    archived = root / "old_store.py"
    archived.write_bytes(
        subprocess.check_output(["git", "show", "34c62452:src/yuki/runtime/protocol_store.py"])
    )
    spec = importlib.util.spec_from_file_location("old_store", archived)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.ProtocolStore


async def main(root, previous_store):
    db = Database(f"sqlite+aiosqlite:///{root / 'db.sqlite'}")
    output = {}
    try:
        for label, writer, reader in (
            ("old_to_new", previous_store(db), ProtocolStore(db)),
            ("new_to_old", ProtocolStore(db), previous_store(db)),
        ):
            original = {
                "transcript": {
                    "items": [{"content": "shared"}] * 2,
                    "continuation": {"payload": [{"k": 1}]},
                },
                "metadata": {"progress": {"model_observations": [{"key": "paid"}] * 2}},
                "pending": [],
                "file_media": [],
            }
            before = await writer.manifest(original)
            previous = await writer.put(before)
            original["transcript"]["continuation"]["payload"].append({"k": 2})
            original["metadata"]["progress"]["context_compaction"] = {
                "previous_protocol_ref": previous
            }
            manifest = await writer.manifest(original)
            restored = await reader.hydrate(manifest)
            actual_refs = await reader.reads(manifest)
            output[label] = {
                "equal": restored == original,
                "prior_held": await reader.reads(before) | {previous} <= actual_refs,
                "same_refs": actual_refs == await writer.reads(manifest),
                "files": len(actual_refs),
                "manifest_bytes": len(json.dumps(manifest).encode()),
            }
        return output
    finally:
        await db.close()


with TemporaryDirectory() as temp:
    directory = Path(temp)
    print(json.dumps(asyncio.run(main(directory, old_store(directory))), indent=2))
