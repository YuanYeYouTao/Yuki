"""The single public personal API contract version."""

import re
from pathlib import Path

CLIENT_API_REVISION = 20


def _build_revision() -> str | None:
    # A source checkout or unlabelled image has no verifiable build revision.
    path = Path(__file__).parents[1] / "build-revision"
    if not path.is_file():
        return None
    revision = path.read_text(encoding="utf-8").strip()
    return revision if re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision) else None


SERVER_REVISION = _build_revision()
