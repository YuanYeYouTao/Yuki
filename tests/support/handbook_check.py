"""Hold the handbook to the running code: every name it uses is resolved live.

Nothing here lists features by hand. Tools come from the application's frozen
manifest, ``/ai`` from the parser's own tables, settings from the config
registry, operator commands from the real argument parser, plugins from
discovery and modules from the index in ``docs/architecture/README.md``. A page
marks each such name as inline code; this module resolves every mark and reports
what no longer exists and what no page explains.
"""

from __future__ import annotations

import argparse
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

import pytest
from yuki_agent_connector import cli as connector_cli

from yuki import __version__, cli
from yuki.admin.config_service import ConfigRegistry
from yuki.config import Settings
from yuki.domain.messages import ChatTool
from yuki.handbook import HandbookPage
from yuki.model_runtime.models import ModelProtocol
from yuki.plugin_host.discovery import PluginDiscovery
from yuki.services.commands.catalog import FAMILIES
from yuki.services.commands.group import GROUP_SWITCH
from yuki.services.commands.help import SELF_HELP
from yuki.services.policies import CommandName

ROOT = Path(__file__).resolve().parents[2]

SPAN = re.compile(r"`([^`\n]+)`")
LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
#: Paths a page cites for further reading, as opposed to paths on her computer.
REPOSITORY = ("docs/", "src/", "scripts/", "migrations/", "packages/", "deploy/")
_WORD = re.compile(r"<[^>]*>|\[[^\]]*\]|\S+")
_SNAKE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")
_ENV = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_SELF_HELP_LINE = re.compile(r"^/ai ([a-z]+)(?: ([a-z]+(?:\|[a-z]+)*))?", re.MULTILINE)
_MANAGED = re.compile(r'yuki\("([^"]+)"\)')
#: This page tells what changed: its names were right at the time, not necessarily today.
HISTORY = "changelog"
#: Personal or deployment data has no place in a public product page.
_PRIVATE = {
    "long number": re.compile(r"\d{6,}"),
    "uuid": re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-"),
    "email": re.compile(r"[\w.]+@[\w-]+\.\w"),
    "address": re.compile(r"\b(?!127\.0\.0\.1\b)\d{1,3}(?:\.\d{1,3}){3}\b"),
    "key": re.compile(r"\bsk-\w"),
}

Tree = dict[str, Any]
#: The child reached by a placeholder such as ``<Space ID>``.
ANY = "<>"


def _chat_tree(categories: set[str], keys: set[str]) -> Tree:
    """The ``/ai`` grammar as the parsers and the built-in help declare it."""

    tree: Tree = {name.value: {} for name in CommandName}
    tree |= {switch: {} for switch in GROUP_SWITCH}
    for name, actions in _SELF_HELP_LINE.findall(SELF_HELP):
        tree[name] = {action: {} for action in filter(None, actions.split("|"))}
    admin: Tree = {"help": {}, "search": {}, "manual": {}}
    for owner in FAMILIES:
        node: Tree = {}
        for command in owner.commands:
            child = node.setdefault(ANY, {}) if command.target_first else node
            if command.target_first:
                node["current"] = child
            for word in command.name.split():
                child = child.setdefault(word, {})
        admin[owner.name] = node
    admin["config"]["list"] = {category: {} for category in categories}
    for action in ("get", "set", "unset"):
        admin["config"][action] = {key: {} for key in keys} | {ANY: {}}
    tree["admin"] = admin
    return tree


def _cli_parser() -> argparse.ArgumentParser:
    """The parser ``yuki`` really runs, taken before it reads any argument."""

    class Captured(Exception):
        pass

    captured: list[argparse.ArgumentParser] = []

    def capture(self: argparse.ArgumentParser, *_: object, **__: object) -> None:
        captured.append(self)
        raise Captured

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(argparse.ArgumentParser, "parse_args", capture)
        with pytest.raises(Captured):
            cli.main()
    return captured[0]


def _indexed_modules() -> set[str]:
    """The current contracts, as the architecture index lists them."""

    index = ROOT / "docs" / "architecture" / "README.md"
    table = index.read_text(encoding="utf-8").split("## 模块索引", 1)[1].split("\n## ", 1)[0]
    return {
        (index.parent / target).resolve().relative_to(ROOT).as_posix()
        for target in LINK.findall(table)
    }


def _shipped_text() -> str:
    """Code and deployment files, where a path or a shell line has to occur."""

    roots = ("src/yuki", "deploy", "packages/yuki-agent-connector/src", "config")
    files = [path for root in roots for path in (ROOT / root).rglob("*") if path.is_file()]
    files += [*ROOT.glob("docker-compose*.yml"), *ROOT.glob("install.*"), ROOT / ".env.example"]
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in files
        if path.suffix in {"", ".py", ".sh", ".ps1", ".yml", ".yaml", ".toml", ".md", ".example"}
        and not path.is_relative_to(ROOT / "src" / "yuki" / "handbook")
        and "__pycache__" not in path.parts
        and path.name != ".DS_Store"
    )


@dataclass
class LiveProduct:
    """What this checkout really offers."""

    tools: dict[str, ChatTool]
    chat: Tree = field(init=False)
    settings: set[str] = field(init=False)
    categories: set[str] = field(init=False)
    plugins: set[str] = field(init=False)
    modules: set[str] = field(init=False)
    operator: set[str] = field(init=False)

    def __post_init__(self) -> None:
        specs = ConfigRegistry().list()
        self.settings = {spec.key for spec in specs}
        self.categories = {spec.category for spec in specs}
        self.chat = _chat_tree(self.categories, self.settings)
        discovery = PluginDiscovery(ROOT / "plugins", yuki_version=__version__)
        self.plugins = {found.manifest.id for found in discovery.discover() if found.manifest}
        self.modules = _indexed_modules()
        self.operator = {
            leaf for name, parser in self.programs.items() for leaf in _commands(parser, name)
        }

    @cached_property
    def programs(self) -> dict[str, argparse.ArgumentParser]:
        return {"yuki": _cli_parser(), "yuki-agent-connector": connector_cli.parser()}

    @cached_property
    def shipped(self) -> str:
        return _shipped_text()

    @cached_property
    def environment(self) -> set[str]:
        names = {name.upper() for name in Settings.model_fields}
        return names | set(_ENV.findall(self.shipped))

    def required(self) -> set[str]:
        """Everything a page has to explain."""

        return (
            {f"tool {name}" for name in self.tools}
            | {f"command /ai {path}" for path in _leaves(self.chat)}
            | {f"settings {category}" for category in self.categories}
            | {f"plugin {name}" for name in self.plugins}
            | {f"module {path}" for path in self.modules}
            | {f"operator {command}" for command in self.operator}
        )

    def resolve(self, span: str) -> set[str]:
        """What one marked name refers to; ``LookupError`` when nothing does."""

        words = _WORD.findall(span)
        if words[0] == "/ai":
            return self._chat_command(words[1:])
        if words[0] in self.programs and len(words) > 1:
            return self._operator_command(words)
        if managed := _MANAGED.fullmatch(span):
            return self._managed_command(_WORD.findall(managed[1]))
        name, call, arguments = span.partition("(")
        if name in self.tools:
            return self._tool(name, arguments.removesuffix(")") if call else "")
        if span in self.settings:
            return {f"setting {span}"}
        if span in self.plugins:
            return {f"plugin {span}"}
        if span in ModelProtocol:
            return set()
        if span in self.categories:  # named only; the list command explains it
            return set()
        if words[0] in {"sh", "python"} and len(words) > 1:
            span = words[1]
        if span.startswith(REPOSITORY):
            if not (ROOT / span).exists():
                raise LookupError("no such file in the repository")
            return {f"module {span}"}
        if _ENV.fullmatch(span):
            if span not in self.environment:
                raise LookupError("no such environment variable")
            return set()
        if _SNAKE.fullmatch(name) or (span.split(".")[0] in self._setting_prefixes):
            raise LookupError("no such tool or setting")
        if not (ROOT / span.lstrip("/")).is_file() and span not in self.shipped:
            raise LookupError("not found in the shipped code")
        return set()

    @cached_property
    def _setting_prefixes(self) -> set[str]:
        return {key.split(".")[0] for key in self.settings}

    def _tool(self, name: str, arguments: str) -> set[str]:
        properties = self.tools[name].parameters["properties"]
        for argument in filter(None, re.split(r"[,，]\s*", arguments)):
            key, _, value = argument.partition("=")
            if key not in properties:
                raise LookupError(f"{name} has no argument {key}")
            allowed = properties[key].get("enum")
            if value and allowed and value.strip('"') not in allowed:
                raise LookupError(f"{name} {key} does not accept {value}")
        return {f"tool {name}"}

    def _chat_command(self, words: list[str]) -> set[str]:
        nodes: list[tuple[str, Tree]] = [("", self.chat)]
        for word in words:
            reached = []
            for path, node in nodes:
                if path.startswith(" admin ") and len(path.split()) == 2:
                    family = next((f for f in FAMILIES if f.name == path.split()[1]), None)
                    default = family.command("") if family else None
                    if default and default.arguments and word not in node:
                        reached.append((path, {}))
                        continue
                if not node:  # arguments of a complete command
                    reached.append((path, node))
                    continue
                for option in word.split("|") if word[0] not in "<[" else [ANY]:
                    if option not in node:
                        raise LookupError(f"/ai{path} has no {option}")
                    reached.append((f"{path} {option}", node[option]))
            nodes = reached
        found = {f"command /ai{path}" for path, _ in nodes}
        for path, _ in nodes:
            _, *rest = path.split(" ")
            if rest[:3] == ["admin", "config", "list"]:
                found.add("command /ai admin config list")
                found |= {f"settings {rest[3]}"} if rest[3:] else set()
            elif rest[:2] == ["admin", "config"] and rest[3:]:
                found.add(f"command /ai admin config {rest[2]}")
        return found

    def _managed_command(self, words: list[str]) -> set[str]:
        """One line of the ``yuki`` tool: its own help and search, else an admin command."""

        if "yuki" not in self.tools:
            raise LookupError("no such tool or setting")
        if words[0] in {"search", "manual"} or words[1:2] == ["<领域>"]:
            return {"tool yuki"}
        return {"tool yuki"} | self._chat_command(
            ["admin", *(words[1:] if words[0] == "help" else words)]
        )

    def _operator_command(self, words: list[str]) -> set[str]:
        nodes = [(words[0], self.programs[words[0]])]
        options = set(nodes[0][1]._option_string_actions)
        given: list[str] = []
        for word in words[1:]:
            path, parser = nodes[0]
            groups = _subcommands(parser)
            if word.startswith("--"):
                given.append(word)
            elif groups:
                for option in word.split("|"):
                    if option not in groups:
                        raise LookupError(f"{path} has no {option}")
                nodes = [
                    (f"{name} {option}", _subcommands(node)[option])
                    for name, node in nodes
                    for option in word.split("|")
                ]
            else:
                given.append(word)
                choices = [a.choices for a in parser._actions if a.choices and not a.option_strings]
                for option in word.split("|") if word[0] not in "<[" else []:
                    if choices and not any(option in allowed for allowed in choices):
                        raise LookupError(f"{path} does not accept {option}")
        for path, parser in nodes:
            known = options | set(parser._option_string_actions)
            for option in (word for word in given if word.startswith("--")):
                if option not in known:
                    raise LookupError(f"{path} has no {option}")
            for action in parser._actions if given else []:
                if action.required and action.option_strings:
                    if not set(action.option_strings) & set(given):
                        raise LookupError(f"{path} needs {action.option_strings[0]}")
        return {f"operator {path}" for path, _ in nodes}

    def problems(self, pages: tuple[HandbookPage, ...]) -> list[str]:
        """Every place where the pages and the code disagree; empty when they match."""

        found: list[str] = []
        explained: set[str] = set()
        names = {page.name for page in pages}
        bare_tools = re.compile(rf"(?<![\w-])(?:{'|'.join(self.tools)})(?![\w-])")
        for page in pages:
            text = f"{page.summary}\n{page.body}"
            for kind, pattern in _PRIVATE.items():
                found += [f"{page.name}: {kind} {n}" for n in pattern.findall(text)]
            if page.name == HISTORY:
                continue
            for span in SPAN.findall(text):
                try:
                    named = self.resolve(span)
                    # A feature page may cite a contract; only architecture explains one.
                    explained |= {
                        name
                        for name in named
                        if page.kind == "architecture" or not name.startswith("module ")
                    }
                except LookupError as error:
                    found.append(f"{page.name}: `{span}`: {error}")
            for keyword in page.keywords:
                prefix, dotted, _ = keyword.partition(".")
                if (
                    keyword.startswith(("/ai", "yuki "))
                    or _SNAKE.fullmatch(keyword)
                    or (dotted and prefix in self._setting_prefixes)
                ):
                    try:
                        self.resolve(keyword)
                    except LookupError as error:
                        found.append(f"{page.name}: keyword {keyword}: {error}")
            for target in LINK.findall(text):
                if target.removesuffix(".md") not in names or not target.endswith(".md"):
                    found.append(f"{page.name}: link to missing page {target}")
            prose = LINK.sub("", SPAN.sub("", text))
            for unmarked in (_SNAKE, _ENV, bare_tools, re.compile(r"/ai\b")):
                found += [f"{page.name}: unmarked name {n}" for n in unmarked.findall(prose)]
            if not page.keywords or max(Counter(page.keywords).values()) > 1:
                found.append(f"{page.name}: keywords are missing or repeated")
            if not page.body.startswith("## "):
                found.append(f"{page.name}: text before the first section")
        found += [f"no page explains {name}" for name in sorted(self.required() - explained)]
        return found


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _commands(parser: argparse.ArgumentParser, path: str) -> set[str]:
    children = _subcommands(parser)
    return {
        leaf for name, child in children.items() for leaf in _commands(child, f"{path} {name}")
    } or {path}


def _leaves(node: Tree, path: str = "") -> set[str]:
    if path == "admin config":
        return {f"{path} {action}" for action in node}
    if path == "admin group":
        return {f"{path} current {action}" for action in node["current"]}
    if not node:
        return {path}
    return {
        leaf for name, child in node.items() for leaf in _leaves(child, f"{path} {name}".strip())
    }
