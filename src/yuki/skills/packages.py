"""Read a public SKILL.md without executing, expanding or granting anything in it."""

from __future__ import annotations

import re
from dataclasses import dataclass
from tempfile import TemporaryFile
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import yaml

from yuki.media.resolver import MediaResolutionError
from yuki.settings_domains import WebSettings
from yuki.skills.store import one_line, skill_name
from yuki.tool_results.redaction import redact_sensitive_text
from yuki.vision.models import MediaReference
from yuki.web.base import WebSearchError, normalize_public_url
from yuki.web.bridge_state import BridgeState
from yuki.web.page_extractor import DirectPageExtractor
from yuki.workspace.store import WorkspaceStore

# A GitHub folder or a file in the web UI. A raw URL needs no rewriting.
_GITHUB = re.compile(r"/([^/]+/[^/]+)(?:/(tree|blob)/(.+))?")
_DOCUMENT = re.compile(r"---[ \t]*\n(.+?)\n---[ \t]*\n(.*)", re.DOTALL)


@dataclass(frozen=True, slots=True)
class Package:
    source: str
    text: str
    name: str
    purpose: str
    body: str


def _raw(source: str) -> str:
    url = urlsplit(source)
    if url.hostname != "github.com":
        return source
    parts = _GITHUB.fullmatch(url.path.rstrip("/"))
    if not parts:
        raise ValueError("请给 GitHub 的目录链接或 SKILL.md 文件链接。")
    repo, kind, path = parts.groups()
    location = f"https://raw.githubusercontent.com/{repo}/{path or 'HEAD'}"
    return location if kind == "blob" else f"{location}/SKILL.md"


def _header(raw: str) -> tuple[str, str]:
    try:
        header = yaml.safe_load(raw)
    except (yaml.YAMLError, RecursionError, ValueError) as exc:
        raise ValueError("SKILL.md 开头的 YAML 格式不对。") from exc
    if not isinstance(header, dict):
        raise ValueError("SKILL.md 缺少名称和用途。")
    name, purpose = header.get("name"), header.get("description")
    if not isinstance(name, str) or skill_name(name) != name or not _portable(name):
        raise ValueError("SKILL.md 的 name 要用小写文字、数字和单个连字符，最多 64 字。")
    if not isinstance(purpose, str) or not purpose.strip():
        raise ValueError("SKILL.md 缺少 description。")
    return name, one_line(purpose)


def _portable(name: str) -> bool:
    return all(part.isalnum() for part in name.split("-"))


async def download(url: str, settings: WebSettings) -> Package:
    # Reuse read_webpage's network, redirect, address and size rules. The normal
    # HTML-to-text step would collapse Markdown indentation and empty lines.
    try:
        source = normalize_public_url(url)
    except WebSearchError as exc:
        raise ValueError(exc.detail) from exc
    if source != redact_sensitive_text(source):
        raise ValueError("请使用不带凭据的公开链接。")
    reader = DirectPageExtractor(
        state=BridgeState(settings.web_search_bridge_state_path),
        timeout_seconds=settings.web_timeout_seconds,
        doh_url=settings.web_doh_url,
    )
    try:
        data = await reader.media.resolve(MediaReference(url=_raw(source)))
        text = data.content.decode("utf-8-sig").replace("\r\n", "\n")
    except (MediaResolutionError, OSError, UnicodeDecodeError) as exc:
        raise ValueError("没有取得公开的 UTF-8 文本，请核对 SKILL.md 链接。") from exc
    finally:
        await reader.close()
    if text != redact_sensitive_text(text):
        raise ValueError("技能文件中疑似包含凭据，移除后再安装。")
    parts = _DOCUMENT.fullmatch(text)
    if not parts or not parts[2].strip():
        raise ValueError("SKILL.md 应包含由 --- 分隔的 YAML 和 Markdown 正文。")
    name, purpose = _header(parts[1])
    # Export supplies one final newline. Markdown indentation and blank lines are content.
    return Package(source, text, name, purpose, parts[2].removesuffix("\n"))


def export(name: str, purpose: str, body: str) -> str:
    """Produce a self-contained text skill, including only the two supported fields."""
    if not _portable(name):
        name = re.sub(r"[-_]+", "-", name).strip("-") or "skill"
    header = yaml.safe_dump(
        {"name": name, "description": purpose}, allow_unicode=True, sort_keys=False
    )
    return f"---\n{header}---\n{body}\n"


def snapshot(store: WorkspaceStore, source: str, text: str) -> str:
    """Freeze the exact UTF-8 file for send, without a writable sandbox copy."""
    identity = str(uuid5(NAMESPACE_URL, source))
    with TemporaryFile() as stream:
        stream.write(text.encode())
        stream.flush()
        store.snapshot(stream.fileno(), "SKILL.md", artifact_id=identity, source_key=source)
    return identity
