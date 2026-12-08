"""Structured application logging without message bodies or credentials."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from nonebot.log import default_filter, default_format, logger

if TYPE_CHECKING:
    from loguru import Record


class JsonFormatter(logging.Formatter):
    """Render stable JSON fields for container log collection."""

    _standard = frozenset(logging.makeLogRecord({}).__dict__)

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in self._standard and key not in {"message", "asctime"}:
                payload[key] = value
        if record.exc_info:
            exception_type = record.exc_info[0]
            exception = record.exc_info[1]
            if exception_type is not None:
                payload["exception_category"] = exception_type.__name__
            if exception is not None:
                payload["exception_message"] = str(exception)[:500]
            payload["exception_traceback"] = self.formatException(record.exc_info)[:4000]
        return json.dumps(payload, ensure_ascii=False, default=str)


def _framework_record(record: Record) -> bool:
    # NoneBot's per-event line carries the sender, the group and the whole message body.
    if record["function"] == "handle_event" and record["level"].name == "SUCCESS":
        return False
    # nonebot.init's DEBUG "Loaded Config" line dumps the whole config: the OneBot
    # access token and every key NoneBot read from the working directory's .env.
    if (
        record["name"] == "nonebot"
        and record["function"] == "init"
        and record["level"].name == "DEBUG"
    ):
        return False
    return bool(default_filter(record))


def configure_logging(level: str) -> None:
    """Configure the root logger and NoneBot's sink exactly once."""

    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())
    logger.remove()
    logger.add(sys.stdout, level=0, diagnose=False, filter=_framework_record, format=default_format)
