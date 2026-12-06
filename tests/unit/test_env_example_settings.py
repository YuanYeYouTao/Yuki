""".env.example documents exactly the environment the deployment reads (#780).

Failure cases written before the change:

E1  .env.example names a key that no Settings field, Compose/script interpolation or
    source reader consumes (MEMORY_EVIDENCE_COMPACTION_*, VISION_LOW_CONFIDENCE_*):
    an operator edits it and nothing happens;
E2  a Settings field is deleted but its key stays in .env.example (LLM_TIMEOUT_SECONDS);
E3  a Settings field is readable from the environment but neither .env.example nor
    the Compose service environment documents it (SUBAGENT_CONCURRENCY).
"""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import AliasChoices

from yuki.config import Settings

ROOT = Path(__file__).resolve().parents[2]
_KEY = re.compile(r"^#?\s*([A-Z][A-Z0-9_]*)=", re.MULTILINE)


def _example_keys() -> set[str]:
    return set(_KEY.findall((ROOT / ".env.example").read_text(encoding="utf-8")))


def _settings_names() -> dict[str, set[str]]:
    names: dict[str, set[str]] = {}
    for name, field in Settings.model_fields.items():
        alias = field.validation_alias
        if isinstance(alias, AliasChoices):
            names[name] = {str(choice).upper() for choice in alias.choices}
        else:
            names[name] = {(alias if isinstance(alias, str) else name).upper()}
    return names


def _deployment_text() -> str:
    files = [
        *ROOT.glob("docker-compose*.yml"),
        *ROOT.glob("scripts/*.sh"),
        *(path for path in (ROOT / "deploy").rglob("*") if path.is_file()),
        *(ROOT / "src").rglob("*.py"),
    ]
    return "\n".join(path.read_text(encoding="utf-8", errors="ignore") for path in files)


def test_every_example_key_has_a_reader() -> None:
    settings = set().union(*_settings_names().values())
    text = _deployment_text()
    unread = sorted(
        key
        for key in _example_keys() - settings
        if not re.search(rf"\$\{{?{key}\b|[\"']{key}[\"']", text)
    )
    assert unread == []


def test_every_settings_field_is_documented() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    provided = set(re.findall(r"^\s+([A-Z][A-Z0-9_]*):", compose, re.MULTILINE))
    documented = _example_keys() | provided
    missing = sorted(name for name, envs in _settings_names().items() if not envs & documented)
    assert missing == []
