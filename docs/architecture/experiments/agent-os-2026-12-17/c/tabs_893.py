"""#893: can a Work pick an existing page before its first browser action?

Real headless Google Chrome on a throwaway profile, driven through the Connector's own
``BrowserHost`` (the same CDP driver the Yuki environment uses). The "model" choosing a
page is a deterministic script (it picks the candidate whose URL the user named), so
this measures the mechanism, not a model. Compares, for a second Work (W2) that wants a
page another Work (W1) opened:

* ``probe``: the old path, a ``snapshot`` without ``tab`` that fails with
  ``tab_not_found`` and lists the pages, then the call again with ``tab``;
* ``read``: the new path, a read of the open pages (``get_environment`` returns the
  same list) and then the call with ``tab``.

Usage (from the repository root, Chrome installed):
    uv run --project packages/yuki-agent-connector python \
        docs/architecture/experiments/agent-os-2026-12-17/c/tabs_893.py OUT.json
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from yuki_agent_connector.chrome import BrowserHost, find_chrome

LIMITS = {"max_dimension": 800, "max_pixels": 500_000}


def page(title: str, body: str) -> str:
    return f"data:text/html,<title>{title}</title><p>{body}</p>"


class Run:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.host = BrowserHost(root, root / "captures", lambda: "none", dict, lambda _: None)
        (root / "captures").mkdir(parents=True, exist_ok=True)
        self.calls: list[dict[str, Any]] = []

    async def call(self, work: str, action: str, **arguments: Any) -> dict[str, Any]:
        started = time.perf_counter()
        result = await self.host.execute(
            {
                "id": str(uuid4()),
                "action": action,
                "arguments": {"owner": work, **LIMITS, **arguments},
            }
        )
        self.calls.append(
            {
                "work": work,
                "action": action,
                "tab_given": "tab" in arguments,
                "error": result.get("error"),
                "ms": round((time.perf_counter() - started) * 1000, 1),
            }
        )
        return result

    async def tabs(self) -> dict[str, Any]:
        started = time.perf_counter()
        result = await self.host.tabs()
        self.calls.append(
            {"work": None, "action": "tabs", "error": None,
             "ms": round((time.perf_counter() - started) * 1000, 1)}
        )
        return result


def choose(candidates: list[dict[str, Any]], url: str) -> dict[str, Any] | None:
    return next((tab for tab in candidates if tab["url"] == url), None)


async def scenario(
    name: str, chrome: str, setup, target_url: str | None, *, restart: bool = False
) -> dict[str, Any]:
    out: dict[str, Any] = {"scenario": name}
    for path in ("probe", "read"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            process = None
            if setup is not None:
                profile = root / "chrome-profile"
                profile.mkdir()
                process = subprocess.Popen(  # noqa: ASYNC220 - the browser outlives this call
                    [chrome, "--headless=new", "--remote-debugging-port=0",
                     f"--user-data-dir={profile}", "--no-first-run",
                     "--no-default-browser-check", "about:blank"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                for _ in range(100):
                    if (profile / "DevToolsActivePort").exists():
                        break
                    await asyncio.sleep(0.1)
            run = Run(root)
            try:
                if setup is not None:
                    await setup(run)
                if restart:
                    # A new Connector process: Chrome stays open, the owner map is gone.
                    await run.host.close()
                    run.host = BrowserHost(
                        root, root / "captures", lambda: "none", dict, lambda _: None
                    )
                setup_calls = len(run.calls)
                failures = 0
                chosen = None
                if path == "probe":
                    if setup is None:
                        # Not executed: with no Chrome running, this snapshot would make
                        # BrowserHost._ensure launch a visible Chrome first (read from code).
                        out[path] = {"executed": False, "launch_on_probe": True}
                        continue
                    first = await run.call("W2", "snapshot")
                    if first.get("error") == "tab_not_found":
                        failures += 1
                        candidates = first.get("tabs", [])
                    else:
                        candidates = []
                else:
                    listed = await run.tabs()
                    candidates = listed["tabs"]
                    out["read_browser_state"] = listed["browser"]
                visible_after = len(run.calls) - setup_calls
                if target_url is not None:
                    chosen = choose(candidates, target_url)
                same_title = len({tab["title"] for tab in candidates}) < len(
                    [tab for tab in candidates if tab["title"]]
                )
                receipt = None
                if chosen is not None:
                    receipt = await run.call("W2", "snapshot", tab=chosen["id"])
                # Later omitted-tab calls: ownership is not transferred by choosing a page.
                later = await run.call("W2", "snapshot") if setup is not None else None
                owner_view = await run.call("W1", "snapshot") if setup is not None else None
                out[path] = {
                    "executed": True,
                    "candidates": len(candidates),
                    "candidate_work_ids": sorted({str(tab.get("work_id")) for tab in candidates}),
                    "same_title_candidates": same_title,
                    "visible_after_calls": visible_after,
                    "extra_failures": failures,
                    "chosen": chosen is not None,
                    "chosen_url_matches": chosen is not None and chosen["url"] == target_url,
                    "chosen_owner": chosen.get("work_id") if chosen else None,
                    "receipt_error": receipt.get("error") if receipt else None,
                    "receipt_tab_matches": bool(receipt)
                    and receipt.get("tab", {}).get("url") == target_url,
                    "later_omitted_tab_error": later.get("error") if later else None,
                    "owner_omitted_tab_url": (owner_view or {}).get("tab", {}).get("url"),
                    "chrome_started_by_read": path == "read"
                    and setup is None
                    and (root / "chrome-profile" / "DevToolsActivePort").exists(),
                    "calls": run.calls,
                }
            finally:
                await run.host.close()
                if process is not None:
                    process.terminate()
                    process.wait(10)
    return out


async def main() -> list[dict[str, Any]]:
    chrome = find_chrome()
    if chrome is None:
        raise SystemExit("Google Chrome is required")
    report = page("Quarterly report", "v1")
    report2 = page("Quarterly report", "v2")

    async def one(run: Run) -> None:
        await run.call("W1", "open", url=report)

    async def same_title(run: Run) -> None:
        await run.call("W1", "open", url=report)
        await run.call("W1", "open", url=report2)

    async def closed(run: Run) -> None:
        opened = await run.call("W1", "open", url=report)
        await run.call("W1", "close", tab=opened["tab"]["id"])
        await run.call("W1", "open", url=page("Other", "kept"))

    async def two_works(run: Run) -> None:
        await run.call("W1", "open", url=report)
        await run.call("W3", "open", url=page("Third work", "w3"))

    results = [
        await scenario("one_page", chrome, one, report),
        await scenario("same_title_two_pages", chrome, same_title, report2),
        await scenario("closed_page", chrome, closed, report),
        await scenario("empty_browser", chrome, None, None),
        await scenario("pages_of_two_works", chrome, two_works, report),
        await scenario("connector_restarted", chrome, one, report, restart=True),
    ]
    return results


def write_results(destination: str, results: list[dict[str, Any]]) -> None:
    Path(destination).write_text(json.dumps(results, indent=2, ensure_ascii=False))
    keys = ("extra_failures", "chosen", "visible_after_calls")
    print(json.dumps(
        [{"scenario": item["scenario"],
          **{path: {k: item[path].get(k) for k in keys}
             for path in ("probe", "read") if item.get(path, {}).get("executed")}}
         for item in results], ensure_ascii=False))


if __name__ == "__main__":
    write_results(sys.argv[1], asyncio.run(main()))
