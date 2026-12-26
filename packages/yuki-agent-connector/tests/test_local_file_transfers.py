"""Selected file descriptors and original whole-transfer receipts use the same journal."""

import base64
import hashlib
import json
import os
import sys

import pytest

from yuki_agent_connector.drivers import DriverError
from yuki_agent_connector.files import CHUNK_BYTES, FileTransfers
from yuki_agent_connector.journal import Journal


@pytest.fixture
def transfers(tmp_path, monkeypatch):
    monkeypatch.setattr("yuki_agent_connector.journal.private_path", lambda *_args, **_kwargs: None)
    journal = Journal(tmp_path / "journal.sqlite3", namespace="original-device")
    yield FileTransfers(journal, journal.path.parent / "captures"), journal
    journal.close()


def command(action, arguments, key="file-request"):
    return {"id": key, "resource": "file", "action": action, "arguments": arguments}


def write_chunk(transfer, path, content, offset, chunk, *, final):
    return command(
        "write",
        {
            "transfer_id": transfer,
            "path": str(path),
            "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "offset": offset,
            "data_base64": base64.b64encode(chunk).decode(),
            "final": final,
        },
        key=f"{transfer}:write:{offset}",
    )


async def test_file_read_keeps_the_selected_fd_when_the_original_path_is_replaced(
    transfers, tmp_path
):
    files, _ = transfers
    path = tmp_path / "selected.bin"
    original = b"selected-original" * 10000
    path.write_bytes(original)
    metadata = await files.execute(command("stat", {"path": str(path)}, "selected-transfer"))
    try:
        replacement = tmp_path / "replacement.bin"
        replacement.write_bytes(b"new bytes at the old pathname")
        try:
            os.replace(replacement, path)
        except PermissionError:
            if sys.platform == "win32":
                pytest.skip("Windows Python open file handle does not grant delete/rename sharing")
            raise
        observed = bytearray()
        offset = 0
        while True:
            page = await files.execute(
                command(
                    "read",
                    {
                        "transfer_id": "selected-transfer",
                        "version": metadata["version"],
                        "offset": offset,
                    },
                )
            )
            observed.extend(base64.b64decode(page["data_base64"]))
            offset = page["next_offset"]
            if page["eof"]:
                break
        assert bytes(observed) == original
        assert path.read_bytes() != original
    finally:
        await files.close()


async def test_file_read_rejects_a_changed_selected_inode(transfers, tmp_path):
    files, _ = transfers
    path = tmp_path / "changing.bin"
    path.write_bytes(b"original")
    metadata = await files.execute(command("stat", {"path": str(path)}, "selected-transfer"))
    try:
        path.write_bytes(b"changed original bytes")
        with pytest.raises(DriverError, match="selected file changed"):
            await files.execute(
                command(
                    "read",
                    {
                        "transfer_id": "selected-transfer",
                        "version": metadata["version"],
                        "offset": 0,
                    },
                )
            )
    finally:
        await files.close()


async def test_chunked_upload_replays_the_original_receipt_without_touching_user_edits(
    transfers, tmp_path
):
    files, journal = transfers
    target = tmp_path / "saved.bin"
    content = b"x" * CHUNK_BYTES + b"last-selected-bytes"
    first = await files.execute(
        write_chunk("original-transfer", target, content, 0, content[:CHUNK_BYTES], final=False)
    )
    assert first["pending"] is True and not target.exists()
    result = await files.execute(
        write_chunk(
            "original-transfer", target, content, CHUNK_BYTES, content[CHUNK_BYTES:], final=True
        )
    )
    assert result["status"] == "succeeded" and target.read_bytes() == content
    assert result["sha256"] == hashlib.sha256(content).hexdigest()
    target.write_bytes(b"later user edit")
    restarted = FileTransfers(journal, journal.path.parent / "captures")
    replay = await restarted.execute(
        command("get", {"transfer_id": "original-transfer", "path": str(target)})
    )
    assert replay["status"] == "succeeded" and replay["sha256"] == result["sha256"]
    assert target.read_bytes() == b"later user edit"
    target.unlink()
    assert (
        await restarted.execute(
            command("get", {"transfer_id": "original-transfer", "path": str(target)})
        )
        == replay
    )
    encoded = journal.db.execute(
        "SELECT command FROM operations WHERE id=?", ("original-transfer",)
    ).fetchone()[0]
    assert "data_base64" not in encoded
    assert json.loads(encoded)["arguments"]["sha256"] == result["sha256"]
    with pytest.raises(DriverError, match="another path"):
        await restarted.execute(
            command(
                "get", {"transfer_id": "original-transfer", "path": str(tmp_path / "different.bin")}
            )
        )
    await files.close()
    await restarted.close()


async def test_upload_lookup_uses_the_original_requested_path_not_its_normalized_result(
    transfers, tmp_path, monkeypatch
):
    files, _ = transfers
    monkeypatch.chdir(tmp_path)
    requested = "./saved.txt"
    content = b"immutable original file effect"
    result = await files.execute(
        write_chunk("relative-transfer", requested, content, 0, content, final=True)
    )
    assert result["path"] != requested
    receipt = await files.execute(
        command("get", {"transfer_id": "relative-transfer", "path": requested})
    )
    assert receipt["status"] == "succeeded" and receipt["sha256"] == result["sha256"]
    await files.close()


def receive_chunk(transfer, name, content, offset, chunk, *, final):
    return {**write_chunk(transfer, name, content, offset, chunk, final=final), "action": "receive"}


async def test_received_files_only_land_in_this_computers_own_folder(
    transfers, tmp_path, monkeypatch
):
    """What the server sends as a name never chooses the place.

    Failure cases: a separator, ``..``, an empty or absolute name writes anywhere; a second
    file of the same name replaces the first; a repeated transfer writes again or loses its
    receipt; an ordinary lookup returns a received file or the other way round.
    """
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "home")
    (tmp_path / "home").mkdir()
    files, _ = transfers
    content = b"x" * CHUNK_BYTES + "最后一段".encode()

    async def receive(transfer, name="报告 1.zip"):
        await files.execute(
            receive_chunk(transfer, name, content, 0, content[:CHUNK_BYTES], final=False)
        )
        return await files.execute(
            receive_chunk(transfer, name, content, CHUNK_BYTES, content[CHUNK_BYTES:], final=True)
        )

    first, second = await receive("one"), await receive("two")
    folder = tmp_path / "home" / "Yuki-Received"
    arrived = sorted(path for path in folder.rglob("*") if path.is_file())
    assert sorted([first["path"], second["path"]]) == [str(path) for path in arrived]
    assert all(path.read_bytes() == content and path.name == "报告 1.zip" for path in arrived)
    assert all(path.parent.parent == folder for path in arrived)

    assert (await receive("one"))["path"] == first["path"]
    receipt = await files.execute(command("received", {"transfer_id": "one", "path": "报告 1.zip"}))
    assert receipt["status"] == "succeeded" and receipt["path"] == first["path"]
    with pytest.raises(DriverError, match="another path"):
        await files.execute(command("get", {"transfer_id": "one", "path": "报告 1.zip"}))
    assert sorted(path for path in folder.rglob("*") if path.is_file()) == arrived

    for name in ("", ".", "..", "../up", "/abs", "a/b", "a\\b", "nul\0"):
        with pytest.raises(DriverError) as refused:
            await receive(f"bad:{name!r}", name)
        assert refused.value.code == "invalid_file_name"
    everything = [path for path in (tmp_path / "home").rglob("*") if path.is_file()]
    assert sorted(everything) == arrived
    await files.close()


async def test_files_are_only_given_out_of_this_computers_own_folder(
    transfers, tmp_path, monkeypatch
):
    """Someone else's path never opens a file elsewhere on this computer.

    Failure cases: an absolute path, ``..``, ``~``, a folder whose name only begins the same
    or a link leads outside; the refusal differs when the file outside does not exist; a
    path an agent reports from inside is refused; the bytes differ or the file stays open.
    """
    home = tmp_path / "home"
    folder = home / "Yuki-Received"
    (folder / "sub").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    files, _ = transfers
    content = b"x" * CHUNK_BYTES + "最后一段".encode()
    (folder / "sub" / "成图.png").write_bytes(content)
    (home / "secret.txt").write_text("private")
    (home / "Yuki-Received-old").mkdir()
    (home / "Yuki-Received-old" / "old.txt").write_text("private")
    outside = [
        str(home / "secret.txt"),
        str(home / "missing.txt"),
        "../secret.txt",
        "~/secret.txt",
        str(home / "Yuki-Received-old" / "old.txt"),
    ]
    if os.name == "posix":
        (folder / "link.txt").symlink_to(home / "secret.txt")
        outside.append("link.txt")
    for index, path in enumerate(outside):
        with pytest.raises(DriverError) as refused:
            await files.execute({**command("fetch", {"path": path}), "id": f"outside-{index}"})
        assert refused.value.code == "outside_received_folder", path
    with pytest.raises(DriverError) as missing:
        await files.execute({**command("fetch", {"path": "missing.png"}), "id": "missing"})
    assert missing.value.code == "file_open_failed"

    inside = ("sub/成图.png", "~/Yuki-Received/sub/成图.png", str(folder / "sub" / "成图.png"))
    for index, path in enumerate(inside):
        opened = await files.execute({**command("fetch", {"path": path}), "id": f"inside-{index}"})
        got = b""
        while len(got) < opened["size"]:
            part = await files.execute(
                command(
                    "read",
                    {
                        "transfer_id": opened["transfer_id"],
                        "version": opened["version"],
                        "offset": len(got),
                    },
                )
            )
            got += base64.b64decode(part["data_base64"])
        assert got == content and opened["name"] == "成图.png"
        await files.execute(command("release", {"transfer_id": opened["transfer_id"]}))
    assert [task for task in files.sources.values() if task.exception() is None] == []
