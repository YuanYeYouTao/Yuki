"""The bot process logs platform events without their bodies or account IDs.

Failure cases, written before the fix (#779):
- at LOG_LEVEL=INFO, NoneBot's per-event line prints a group message's text, sender
  and group ID, so private text and `/ai link` codes reach the container log;
- a notice event (a recall) prints its whole payload, account IDs included;
- LOG_LEVEL=DEBUG brings the same lines back;
- the fix silences NoneBot's other warnings, or stops the framework sink entirely.

Each case runs the real entrypoint configuration (`yuki.main.bootstrap`) in a fresh
process and feeds OneBot v11 events through NoneBot's own `handle_event`. The control
run keeps NoneBot's stock logging, proving the capture would see the lines.
"""

import json
import os
import subprocess
import sys

import pytest

BODY = "private-body /ai link 4711"
SENDER, GROUP, OPERATOR = "13572468", "24681357", "97531864"

SCRIPT = """
import asyncio, json, sys
import nonebot
from yuki import main
from yuki.config import Settings

mode, level, database = sys.argv[1:4]
if mode == "stock":
    main.configure_logging = lambda _level: None
main.bootstrap(Settings.model_validate({
    "database_url": f"sqlite+aiosqlite:///{database}",
    "llm_provider": "fake",
    "llm_model": "fake-model",
    "log_level": level,
    "onebot_access_token": "",
}))
from nonebot.adapters.onebot.v11 import Adapter, Bot
from nonebot.message import handle_event

bot = Bot(Adapter(nonebot.get_driver()), "80001")
events = [Adapter.json_to_event(payload) for payload in json.loads(sys.argv[4])]
async def run():
    for event in events:
        await handle_event(bot, event)
asyncio.run(run())
nonebot.logger.warning("framework-warning-kept")
"""

EVENTS = [
    {
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "time": 1,
        "self_id": 80001,
        "message_id": 501,
        "user_id": int(SENDER),
        "group_id": int(GROUP),
        "message": [{"type": "text", "data": {"text": BODY}}],
        "raw_message": BODY,
        "font": 0,
        "sender": {"user_id": int(SENDER), "nickname": "sender"},
    },
    {
        "post_type": "notice",
        "notice_type": "group_recall",
        "time": 2,
        "self_id": 80001,
        "group_id": int(GROUP),
        "user_id": int(SENDER),
        "operator_id": int(OPERATOR),
        "message_id": 501,
    },
]


def bot_output(tmp_path, mode, level):
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"LOG_LEVEL", "ONEBOT_ACCESS_TOKEN", "ENVIRONMENT"}
    }
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            SCRIPT,
            mode,
            level,
            str(tmp_path / "yuki.db"),
            json.dumps(EVENTS),
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout + result.stderr


def test_stock_framework_logging_would_print_bodies(tmp_path):
    output = bot_output(tmp_path, "stock", "INFO")
    assert BODY in output and OPERATOR in output


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
def test_bot_logs_keep_platform_events_out(tmp_path, level):
    output = bot_output(tmp_path, "yuki", level)
    assert "framework-warning-kept" in output
    for secret in (BODY, "4711", SENDER, GROUP, OPERATOR):
        assert secret not in output


# Failure cases, written before the fix:
# - at LOG_LEVEL=DEBUG, NoneBot's startup line "Loaded Config" prints the
#   onebot_access_token Yuki hands to nonebot.init;
# - the same line prints every key NoneBot reads from the working directory's .env
#   (model and platform credentials);
# - the fix hides NoneBot's other startup and DEBUG lines or its warnings.
CONFIG_SCRIPT = """
import sys
import nonebot
from yuki import main
from yuki.config import Settings

mode, database, token = sys.argv[1:4]
if mode == "stock":
    main.configure_logging = lambda _level: None
main.bootstrap(Settings.model_validate({
    "database_url": f"sqlite+aiosqlite:///{database}",
    "llm_provider": "fake",
    "llm_model": "fake-model",
    "log_level": "DEBUG",
    "onebot_access_token": token,
}))
nonebot.logger.debug("framework-debug-kept")
nonebot.logger.warning("framework-warning-kept")
"""
TOKEN, DOTENV_SECRET = "onebot-secret-2468", "dotenv-secret-7351"


@pytest.mark.parametrize("mode", ["stock", "yuki"])
def test_debug_startup_keeps_credentials_out(tmp_path, mode):
    (tmp_path / ".env").write_text(f"PLATFORM_FIXTURE_API_KEY={DOTENV_SECRET}\n")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"LOG_LEVEL", "ONEBOT_ACCESS_TOKEN", "ENVIRONMENT"}
    }
    result = subprocess.run(
        [sys.executable, "-c", CONFIG_SCRIPT, mode, str(tmp_path / "yuki.db"), TOKEN],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    if mode == "stock":
        # The control: NoneBot's own logging prints both credentials.
        assert TOKEN in output and DOTENV_SECRET in output
        return
    assert "Current Env" in output and "framework-debug-kept" in output
    assert "framework-warning-kept" in output
    assert TOKEN not in output and DOTENV_SECRET not in output
