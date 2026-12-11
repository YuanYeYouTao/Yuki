"""The real screen backend of the platform running the tests (task book §5.7, §8).

GitHub-hosted runners cannot grant macOS screen recording or Accessibility, so on macOS
this checks the fact probes and that a missing grant is reported instead of a black
image (D1). Windows runners have an interactive desktop: the real GDI capture is checked,
and on CI only (never on a developer's computer) a real ``SendInput`` move proves the
image-to-cursor mapping under per-monitor-v2 DPI (M6). Linux has no Connector GUI.
Artifact: test-results/device-computer/native-<platform>.json (and the capture).

The owner's input on macOS (D15), failure cases written before the code:

- Pointer movement alone (``kCGEventMouseMoved``), a key release or a modifier change counts
  as the owner's input and makes Yuki yield.
- A key press, a press of any mouse button, a drag with any button or a scroll wheel is
  missed because only one event type (or ``kCGAnyInputEventType``) is read.
- The most recent of the deliberate events is not the one used (the oldest, or the first read).
- A state other than the combined session state is read, losing Screen Sharing and remote
  control input.
- The real constants or calls fail on an actual Mac (the native test reads them for real).
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import sys
from pathlib import Path
from typing import Any

import pytest
from desk_support import ARTIFACTS

from yuki_agent_connector.desk import Desk
from yuki_agent_connector.screen import frame, native_backend, to_global

LIMITS = {"max_dimension": 1568, "max_pixels": 1_500_000}


def jpeg_size(data: bytes) -> tuple[int, int]:
    index = 2
    while data[index + 1] not in (0xC0, 0xC1, 0xC2):
        index += 2 + struct.unpack(">H", data[index + 2 : index + 4])[0]
    height, width = struct.unpack(">HH", data[index + 5 : index + 9])
    return width, height


async def test_native_backend_facts_and_screenshot(tmp_path: Path) -> None:
    lines: list[dict[str, Any]] = []
    backend = native_backend()
    desk = Desk(tmp_path, backend, lines.append, lambda: None)
    desk.announce()
    record: dict[str, Any] = {"platform": sys.platform, "lines": lines}
    command = {"id": "native-shot", "resource": "computer", "action": "screenshot"}
    shot = await desk.execute({**command, "arguments": LIMITS})
    record["screenshot"] = shot
    try:
        if sys.platform not in {"darwin", "win32"}:
            assert backend is None and desk.facts() is None
            assert shot["error"] == "device_not_supported"
            assert [line["type"] for line in lines] == ["control"]
            return
        assert backend is not None
        facts = desk.facts()
        record["facts"] = facts
        assert facts is not None
        displays = facts["displays"]
        assert displays and [item["primary"] for item in displays].count(True) == 1
        assert all(item["scale"] >= 1 and item["bounds"]["width"] > 0 for item in displays)
        assert lines[-1] == {
            "type": "permissions",
            "screen": facts["screen"],
            "input": facts["input"],
        }
        # The real last-input reads (D15 on macOS: every deliberate event type exists).
        earliest, latest = backend.last_input()
        quiet = backend.idle()
        record["last_input"] = {"earliest": earliest, "latest": latest, "idle": quiet}
        assert earliest <= latest and quiet >= 0
        unavailable = backend.unavailable()
        record["unavailable"] = unavailable
        if sys.platform == "win32":
            assert (facts["screen"], facts["input"]) == (True, True)
        if unavailable is not None:
            assert shot["error"] == unavailable["error"]
            return
        if not facts["screen"]:
            # D1: no grant → a named failure, never a black or wallpaper-only image.
            assert shot["error"] == "screen_permission_required"
            return
        primary = next(display for display in backend.displays() if display.primary)
        size = frame(primary, **LIMITS)
        assert (shot["width"], shot["height"]) == size, shot
        capture = Path(shot["image"]["path"])
        assert jpeg_size(capture.read_bytes()) == size  # noqa: ASYNC240
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        shutil.copy(capture, ARTIFACTS / f"native-{sys.platform}.jpg")
        if sys.platform == "win32" and os.environ.get("CI"):
            import ctypes
            from ctypes import wintypes

            x, y = size[0] // 3, size[1] // 2
            moved = await desk.execute(
                {
                    "id": "native-move",
                    "resource": "computer",
                    "action": "move",
                    "arguments": {**LIMITS, "x": x, "y": y},
                }
            )
            record["move"] = moved
            assert moved["submitted"] is True, moved
            cursor = wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(cursor))
            expected = to_global(primary, **LIMITS, x=x, y=y)
            record["cursor"] = {"actual": [cursor.x, cursor.y], "expected": expected}
            # One virtual-desk unit is a fraction of a pixel; allow its rounding.
            assert abs(cursor.x - expected[0]) <= 1 and abs(cursor.y - expected[1]) <= 1
            assert [line["phase"] for line in lines if line["type"] == "activity"] == [
                "start",
                "end",
            ]
    finally:
        await desk.close()
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        (ARTIFACTS / f"native-{sys.platform}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )


@pytest.mark.skipif(sys.platform != "darwin", reason="the macOS backend's choice of events")
def test_macos_counts_only_deliberate_input(monkeypatch: pytest.MonkeyPatch) -> None:
    from yuki_agent_connector import screen_macos
    from yuki_agent_connector.screen_macos import MacScreen, Quartz

    deliberate = {
        "key down": Quartz.kCGEventKeyDown,
        "left button": Quartz.kCGEventLeftMouseDown,
        "right button": Quartz.kCGEventRightMouseDown,
        "other button": Quartz.kCGEventOtherMouseDown,
        "left drag": Quartz.kCGEventLeftMouseDragged,
        "right drag": Quartz.kCGEventRightMouseDragged,
        "other drag": Quartz.kCGEventOtherMouseDragged,
        "scroll": Quartz.kCGEventScrollWheel,
    }
    since: dict[int, float] = {}
    states: set[int] = set()

    def seconds(state: int, kind: int) -> float:
        states.add(state)
        if kind == Quartz.kCGAnyInputEventType:
            return min([1000.0, *since.values()])
        return since.get(kind, 1000.0)

    monkeypatch.setattr(screen_macos.Quartz, "CGEventSourceSecondsSinceLastEventType", seconds)
    screen = MacScreen()
    since.update(
        {
            Quartz.kCGEventMouseMoved: 0.01,
            Quartz.kCGEventKeyUp: 0.01,
            Quartz.kCGEventFlagsChanged: 0.01,
            Quartz.kCGEventLeftMouseUp: 0.01,
        }
    )
    assert screen.idle() == 1000.0
    for name, kind in deliberate.items():
        since[kind] = 0.5
        assert screen.idle() == 0.5, name
        earliest, latest = screen.last_input()
        assert earliest <= latest
        del since[kind]
    # The most recent deliberate event wins.
    since.update({Quartz.kCGEventKeyDown: 3.0, Quartz.kCGEventScrollWheel: 0.2})
    assert screen.idle() == 0.2
    assert states == {Quartz.kCGEventSourceStateCombinedSessionState}


@pytest.mark.skipif(sys.platform != "darwin", reason="CoreGraphics display list")
async def test_macos_display_that_has_left_is_not_a_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CoreGraphics can still list a display that has already left (a monitor going to sleep
    or being swapped for a virtual one, a remote-control session changing the topology):
    its real bounds are 0x0 and it has no current mode. On 2026-12-05 every ``computer``
    call on the owner's Mac mini raised ``ZeroDivisionError`` on such a display and came
    back ``action_unknown``.

    Failure cases, written before the code:

    - ``displays()`` divides by the departed display's zero width (``ZeroDivisionError``), so
      the published facts and every screenshot or input fail.
    - The departed display is published (width 0, scale 0) or chosen as the target.
    - The displays that are really there are dropped along with it.
    - With nothing else listed, the call is not a plain ``display_unavailable`` failure.

    Only the list is altered; every geometry read of the departed ID is real CoreGraphics.
    """
    from yuki_agent_connector import screen_macos
    from yuki_agent_connector.screen_macos import MacScreen, Quartz

    real = Quartz.CGGetActiveDisplayList
    _, present, count = real(32, None, None)
    present = list(present[:count])
    _, online, online_count = Quartz.CGGetOnlineDisplayList(32, None, None)
    departed = max([*present, *online[:online_count], 0]) + 1000
    bounds = Quartz.CGDisplayBounds(departed)
    record: dict[str, Any] = {
        "present": present,
        "departed": departed,
        "departed_bounds": [bounds.size.width, bounds.size.height],
        "departed_mode": Quartz.CGDisplayCopyDisplayMode(departed) is not None,
    }
    assert Quartz.CGRectIsEmpty(bounds) and not record["departed_mode"]
    listed = [*present, departed]

    def active(capacity: int, displays: Any, _count: Any) -> tuple[int, list[int], int]:
        return 0, listed, len(listed)

    monkeypatch.setattr(screen_macos.Quartz, "CGGetActiveDisplayList", active)
    screen = MacScreen()
    try:
        found = screen.displays()
        record["displays"] = [display.fact() for display in found]
        assert [int(display.id) for display in found] == present
        assert all(display.width > 0 and display.pixel_width > 0 for display in found)

        listed = [departed]
        record["only_departed"] = [display.fact() for display in screen.displays()]
        assert record["only_departed"] == []
        desk = Desk(tmp_path, screen, lambda line: None, lambda: None)
        monkeypatch.setattr(screen, "permissions", lambda: (True, True))
        monkeypatch.setattr(screen, "unavailable", lambda: None)
        shot = await desk.execute(
            {
                "id": "departed-shot",
                "resource": "computer",
                "action": "screenshot",
                "arguments": LIMITS,
            }
        )
        record["screenshot"] = shot
        assert shot["status"] == "failed" and shot["error"] == "display_unavailable", shot
        await desk.close()
    finally:
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        (ARTIFACTS / "native-departed-display.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS SkyLight display hotplug")
async def test_macos_display_hotplug_updates_displays_and_screenshot(tmp_path: Path) -> None:
    """Hotplugging a new display (e.g. a virtual display for remote control replacing a
    physical monitor) gives it a new CGDirectDisplayID. On macOS, SkyLight's
    ``CGDisplayCopyDisplayMode`` walks ``gDisplayList``, which only learns about new IDs
    when a WindowServer connection exists and the main thread pumps pending events.

    Failure cases, written before the code:

    - After ``MacScreen`` has read ``displays()`` once, a newly created display ID is
      missing from ``gDisplayList``, so ``CGDisplayCopyDisplayMode`` returns ``None``,
      ``displays()`` skips it (returning ``[]`` when it replaced the prior display), and
      ``computer(action=screenshot)`` returns ``display_unavailable``.
    - Calling ``Desk.execute()`` or ``Desk.facts()`` off the event loop via
      ``asyncio.to_thread`` fails to refresh because pumping on a worker thread does not
      drain the main queue / WindowServer datagram stream.
    - A HiDPI (2x) hotplugged display reports wrong backing pixels/scale or is dropped.
    - After the virtual display is destroyed and macOS assigns yet another display ID,
      ``displays()`` and ``computer(action=screenshot)`` stay stuck on ``display_unavailable``.
    """
    import asyncio
    import time

    from yuki_agent_connector.screen_macos import MacScreen, Quartz

    screen = MacScreen()
    desk = Desk(tmp_path, screen, lambda line: None, lambda: None)
    before_facts = desk.facts()
    assert before_facts is not None

    child_code = """
import objc, sys
desc = objc.lookUpClass("CGVirtualDisplayDescriptor").alloc().init()
desc.setName_("YukiHotplugTest")
desc.setMaxPixelsWide_(1600)
desc.setMaxPixelsHigh_(1200)
desc.setSizeInMillimeters_((200, 150))
desc.setProductID_(0x1239)
desc.setVendorID_(0x5678)
desc.setSerialNum_(0x0006)
mode = objc.lookUpClass("CGVirtualDisplayMode").alloc().initWithWidth_height_refreshRate_(
    800, 600, 60.0
)
settings = objc.lookUpClass("CGVirtualDisplaySettings").alloc().init()
settings.setHiDPI_(1)
settings.setModes_([mode])
disp = objc.lookUpClass("CGVirtualDisplay").alloc().initWithDescriptor_(desc)
ok = disp.applySettings_(settings) if disp else False
print(f"CREATED {disp.displayID() if disp else 0} {int(bool(ok))}", flush=True)
sys.stdin.readline()
"""
    record: dict[str, Any] = {"before_displays": before_facts["displays"]}
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        child_code,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        raw_line = await proc.stdout.readline() if proc.stdout is not None else b""
        line = raw_line.decode().strip()
        if not line.startswith("CREATED"):
            stderr = (await proc.stderr.read()).decode() if proc.stderr is not None else ""
            pytest.skip(f"CGVirtualDisplay unavailable in this macOS environment: {stderr!r}")
        _, raw_id, raw_ok = line.split()
        new_id = int(raw_id)
        if not new_id or raw_ok != "1":
            pytest.skip(f"CGVirtualDisplay failed to apply settings: {line}")
        record["created_display_id"] = str(new_id)

        # Wait until WindowServer exposes the newly created display in CGGetActiveDisplayList.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _, active_ids, active_count = Quartz.CGGetActiveDisplayList(32, None, None)
            if new_id in active_ids[:active_count]:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.skip(f"WindowServer did not activate virtual display {new_id}")

        # Exercise the real Desk.execute() path (which runs _computer inside asyncio.to_thread).
        hotplug_shot = await desk.execute(
            {
                "id": "hotplug-shot",
                "resource": "computer",
                "action": "screenshot",
                "arguments": {**LIMITS, "display": str(new_id)},
            }
        )
        hotplug_facts = desk.facts()
        assert hotplug_facts is not None
        record["hotplug_displays"] = hotplug_facts["displays"]
        record["hotplug_shot"] = hotplug_shot

        found = next(
            (item for item in hotplug_facts["displays"] if item["id"] == str(new_id)), None
        )
        assert found is not None, record
        assert found["bounds"]["width"] == 800.0 and found["bounds"]["height"] == 600.0, found
        assert found["scale"] == 2.0, found

        unavailable = screen.unavailable()
        if unavailable is None and hotplug_facts["screen"]:
            assert hotplug_shot["status"] == "succeeded", hotplug_shot
            assert hotplug_shot["display"] == str(new_id), hotplug_shot
            capture = Path(hotplug_shot["image"]["path"])
            assert jpeg_size(capture.read_bytes()) == (  # noqa: ASYNC240
                hotplug_shot["width"],
                hotplug_shot["height"],
            )
            ARTIFACTS.mkdir(parents=True, exist_ok=True)
            shutil.copy(capture, ARTIFACTS / "native-display-hotplug-virtual.jpg")
        else:
            assert hotplug_shot.get("error") != "display_unavailable", hotplug_shot
    finally:
        if proc.stdin is not None:
            proc.stdin.write(b"done\n")
            await proc.stdin.drain()
        await asyncio.wait_for(proc.wait(), timeout=5.0)

    try:
        # Wait for WindowServer to remove the virtual display and settle the remaining/restored one.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _, active_ids, active_count = Quartz.CGGetActiveDisplayList(32, None, None)
            if active_count > 0 and new_id not in active_ids[:active_count]:
                break
            await asyncio.sleep(0.05)

        after_shot = await desk.execute(
            {
                "id": "after-hotplug-shot",
                "resource": "computer",
                "action": "screenshot",
                "arguments": LIMITS,
            }
        )
        after_facts = desk.facts()
        assert after_facts is not None
        record["after_displays"] = after_facts["displays"]
        record["after_shot"] = after_shot
        assert after_facts["displays"], record
        assert all(item["id"] != str(new_id) for item in after_facts["displays"]), record
        if screen.unavailable() is None and after_facts["screen"]:
            assert after_shot["status"] == "succeeded", after_shot
            capture = Path(after_shot["image"]["path"])
            assert jpeg_size(capture.read_bytes()) == (
                after_shot["width"],
                after_shot["height"],
            )
            ARTIFACTS.mkdir(parents=True, exist_ok=True)
            shutil.copy(capture, ARTIFACTS / "native-display-hotplug-restored.jpg")
        else:
            assert after_shot.get("error") != "display_unavailable", after_shot
    finally:
        await desk.close()
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        (ARTIFACTS / "native-display-hotplug.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
