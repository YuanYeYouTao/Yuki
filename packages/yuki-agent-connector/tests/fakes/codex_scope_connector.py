"""A connector process that dispatches one full-scope Codex prompt and then waits.

Usage: python codex_scope_connector.py <journal> <codex endpoint> <cwd> <session or ->

The test kills it with SIGKILL while the prompt still waits on the Codex owner, so
nothing after that point runs: no answer handling, no cleanup, no receipt.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from yuki_agent_connector.config import Config, Instance
from yuki_agent_connector.connector import Connector
from yuki_agent_connector.journal import Journal


async def main(journal_path: str, endpoint: str, cwd: str, session: str) -> None:
    spec = Instance("codex", "codex", "Codex", "unused", cwd=cwd, endpoint=endpoint)
    journal = Journal(Path(journal_path), namespace="server/device")
    connector = Connector(Config("ws://localhost/", "device", "token", [spec]), journal)
    await connector.start_drivers()
    await asyncio.gather(*list(connector._startup))
    command = {
        "type": "command",
        "id": "full",
        "instance_id": "codex",
        "action": "prompt",
        "arguments": {
            "prompt": "fix",
            "scope": {"write_paths": ["/"], "network": True, "commands": ["*"]},
        },
    }
    if session != "-":
        command["session_id"] = session
    await connector.dispatch(command)
    await asyncio.Event().wait()


asyncio.run(main(*sys.argv[1:]))
