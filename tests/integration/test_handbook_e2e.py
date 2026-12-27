"""The handbook, held to the application it describes (issue 957).

Failure cases, listed before the implementation:

* H1  A built-in tool, ``/ai`` command, server or connector command, runtime config category
      or bundled plugin is added and no page explains it; a module enters the architecture
      index and no architecture page explains it.
* H2  A feature is deleted or renamed and a page, a summary or a keyword still names it: a
      tool, a tool argument, a chat command, an operator command or option, a setting, an
      environment variable, a path, a cited document. Written without the code mark, it would
      escape the check.
* H3  The source tree reads fine but the wheel, and so the image, ships no pages or old ones.
* H4  The pages are missing or damaged: chat must start and answer as before; only the
      handbook itself reports the failure.
* H5  The directory, or one page, is longer than one tool result and arrives cut.
* H6  Deployment data, personal data or internal identifiers get into a public page.
* H7  An ordinary person asks about something only the owner may use: the page has to say who
      may use it, so she can explain it without granting it.
* H8  A page has text outside its sections, or a section without content: a search returns one
      section, which must make sense alone. An architecture page gives facts without the
      reason, what to conclude from them, or where the full contract is.
* H9  A page cannot be found with everyday words: no keywords, or the questions people really
      ask point at a page that no longer exists.
* H10 Unknown page name: ``page`` answers ``None``, never a similar page.
* H11 A page speaks of one operating system where Windows, macOS and Linux all work, or gives
      a connector command that the connector does not have.
* H12 A server command is shown with its arguments but without an option it refuses to run
      without, so whoever copies it gets an error.
* H13 The changelog page tells less than ``CHANGELOG.md``: an entry of the newest version is
      missing or stands there in both languages, an earlier version is missing, a section is
      empty. Or a name that was right in its time fails the check, or counts as explained.

H3 runs outside the source tree in ``scripts/verify_handbook_wheel.py`` (CI job ``vec1``) and
on the built image (CI job ``sandbox-compose``). The registries used here are the running
ones; see ``tests/support/handbook_check.py``.

Artifact: ``test-results/handbook/handbook-e2e.json`` with the directory as she reads it, the
sizes, and which page explains which name.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest
from tests.conftest import make_settings
from tests.support.handbook_check import HISTORY, ROOT, SPAN, LiveProduct
from tests.support.model_profiles import write_fake_profiles

from yuki import handbook
from yuki.config import Settings
from yuki.container import ApplicationContainer
from yuki.handbook import HandbookPage, page, pages

ARTIFACT = ROOT / "test-results" / "handbook" / "handbook-e2e.json"
QUESTIONS = ROOT / "tests" / "fixtures" / "handbook_questions.json"
SCENARIOS = ("H1", "H2", "H4", "H5", "H6", "H7", "H8", "H9", "H10", "H11", "H12", "H13")
#: What a reader needs from each kind of page, whatever else it says.
SECTIONS = {
    "feature": {"做什么", "怎么说", "谁能用"},
    "architecture": {"为什么这样", "怎么判断", "原文"},
}


def _application(database, tmp_path: Path) -> ApplicationContainer:
    return ApplicationContainer(
        make_settings(
            database.url,
            model_profiles_file=write_fake_profiles(tmp_path / "models.toml"),
            plugin_system_enabled=False,
            plugin_directory=tmp_path / "plugins",
            workspace_directory=tmp_path / "artifacts",
            conversation_media_cache_directory=tmp_path / "conversation-media",
            social_transfer_directory=tmp_path / "transfer",
            semantic_participation_state_path=tmp_path / "participation.sqlite3",
            web_mode="tavily",
            tavily_api_key="offline-fixture",
            automation_enabled=True,
        ),
        database=database,
    )


@pytest.fixture
async def product(database, tmp_path) -> LiveProduct:
    app = _application(database, tmp_path)
    try:
        definitions = await app.main_agent_contract.definitions()
    finally:
        await asyncio.wait_for(app.close(), 5)
    return LiveProduct({tool.name: tool for tool in definitions})


def _sections(body: str) -> dict[str, str]:
    parts = re.split(r"^## (.+)$", body, flags=re.MULTILINE)[1:]
    return dict(zip(parts[::2], (text.strip() for text in parts[1::2]), strict=True))


def _directory() -> str:
    return "\n".join(f"{item.name}: {item.summary}" for item in pages())


def _altered(name: str, old: str, new: str) -> tuple[HandbookPage, ...]:
    target = page(name)
    assert target is not None and old in target.body, (name, old)
    changed = replace(target, body=target.body.replace(old, new))
    return tuple(changed if item.name == name else item for item in pages())


async def test_handbook_matches_the_running_product(product, tmp_path, monkeypatch):
    # H1, H2, H6 and the marks themselves: the pages as they are shipped.
    assert product.problems(pages()) == []

    # H1: a new tool, command, category, plugin or module without a page is reported.
    grown = LiveProduct(
        product.tools | {"new_tool": replace(product.tools["send"], name="new_tool")}
    )
    grown.chat["newcommand"] = {}
    grown.chat["admin"]["work"]["newaction"] = {}
    grown.categories.add("newcategory")
    grown.plugins.add("new-plugin")
    grown.modules.add("docs/architecture/new-module.md")
    grown.operator.add("yuki newcommand")
    assert grown.problems(pages()) == [
        "no page explains command /ai admin work newaction",
        "no page explains command /ai newcommand",
        "no page explains module docs/architecture/new-module.md",
        "no page explains operator yuki newcommand",
        "no page explains plugin new-plugin",
        "no page explains settings newcategory",
        "no page explains tool new_tool",
    ]

    # H2: whatever a page still names after it is gone is reported, marked or not.
    for wrong, reason in {
        "`get_coding_agents`": "no such tool or setting",
        "`wait(moon_phase)`": "wait has no argument moon_phase",
        "`manage_task(action=explode)`": "manage_task action does not accept explode",
        "`/ai relationship list`": "/ai has no relationship",
        "`/ai admin person promote`": "/ai admin person has no promote",
        "`/ai admin config get voice.enabled`": "/ai admin config get has no voice.enabled",
        "`yuki relationship show`": "has no relationship",
        "`yuki admin model show --all`": "has no --all",
        "`yuki admin work cancel|explode <任务ID>`": "has no explode",
        "`yuki admin model secret set <名称>`": "needs --from-env",
        "`yuki-agent-connector service restart`": "does not accept restart",
        "`yuki-agent-connector pair --token x`": "has no --token",
        "`conversation.voice_enabled`": "no such tool or setting",
        "`VOICE_OUTPUT_ENABLED`": "no such environment variable",
        "`/workspace/notes/unknown.md`": "not found in the shipped code",
        "`docs/architecture/relationship.md`": "no such file in the repository",
        "get_coding_agents": "unmarked name get_coding_agents",
        "/ai help": "unmarked name /ai",
        "[旧页](relationship.md)": "link to missing page relationship.md",
    }.items():
        found = product.problems(_altered("schedules", "## 限制\n", f"## 限制\n\n{wrong}\n"))
        assert any(item.startswith("schedules: ") and reason in item for item in found), wrong

    # H2: a line for the one management tool names a command that exists there too.
    for line in ("help config", "search 改设置", "config set reply.delay_max_seconds 1"):
        assert "tool yuki" in product.resolve(f'yuki("{line}")')
    for line in ("help relationship", "config explode", "config get voice.enabled"):
        with pytest.raises(LookupError):
            product.resolve(f'yuki("{line}")')

    # H11: whoever reads one page learns what holds on each system (her own one is Linux).
    for item in pages():
        if item.name == HISTORY:  # a change may concern one system only
            continue
        named = {name for name in ("windows", "mac", "linux") if name in item.body.casefold()}
        assert named <= {"linux"} or len(named) == 3, (item.name, named)

    # H6: numbers and identifiers of a real deployment are reported.
    for private in ("QQ 1234567", "a@example.com", "10.0.0.8"):
        altered = _altered("schedules", "## 限制\n", f"## 限制\n\n{private}\n")
        assert product.problems(altered), private

    # H13: the past may name what is gone, explains nothing of today and stays free of numbers.
    past = _altered(HISTORY, "## 谁能用\n", "## 谁能用\n\n`relationship_score`、`new_tool`\n")
    assert product.problems(past) == []
    assert "no page explains tool new_tool" in grown.problems(past)
    assert product.problems(_altered(HISTORY, "## 谁能用\n", "## 谁能用\n\nQQ 1234567\n"))

    questions = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    _check_reading(questions)
    _check_changelog(tmp_path, monkeypatch)
    _check_damage(monkeypatch)
    _write_artifact(product, questions)


def _check_reading(questions: list[dict[str, str]]) -> None:
    # H5: one tool result holds the whole directory, and any page.
    budget = Settings.model_fields["agent_tool_result_max_characters"].default
    assert len(_directory()) < budget
    assert all(len(item.body) < budget for item in pages())

    # H7, H8: every section has content, and each kind of page answers what its reader needs.
    for item in pages():
        sections = _sections(item.body)
        assert SECTIONS[item.kind] <= set(sections), item.name
        assert all(sections.values()), item.name

    # H9: at least two everyday questions lead to each page, and to no page that is gone.
    asked = [entry["page"] for entry in questions]
    assert all(set(entry) == {"question", "page"} for entry in questions)
    assert len({entry["question"] for entry in questions}) == len(questions)
    assert {item.name for item in pages()} == set(asked)
    assert min(asked.count(item.name) for item in pages()) >= 2

    # H10, and the agreed shape: features first, sorted, frozen, looked up by exact name.
    order = [(item.kind != "feature", item.name) for item in pages()]
    assert order == sorted(order) and len({name for _, name in order}) == len(order)
    assert all(page(item.name) is item for item in pages())
    assert page("no-such-page") is None and page("Schedules") is None and page("") is None
    with pytest.raises(FrozenInstanceError):
        pages()[0].name = "changed"


def _check_changelog(tmp_path: Path, monkeypatch) -> None:
    # H13, on the real file: every Chinese line of the newest version, every earlier version.
    newest, *earlier = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split("\n## ")[1:]
    body = page(HISTORY).body
    for line in newest.splitlines()[1:]:
        if line.startswith("- "):
            assert (line in body) == bool(re.search(r"[\u3400-\u9fff]", line)), line
    listed = _sections(body)["更早的版本"]
    assert all(f"- {version.splitlines()[0]}" in listed for version in earlier)

    # H13, on the shapes a changelog takes: loose entries, groups, an introduction with a link.
    sample = tmp_path / "CHANGELOG.md"
    sample.write_text(
        "# 更新日志\n\n## 未发布\n\n- 新的一条，\n  写在两行。\n- A new one,\n  on two lines.\n\n"
        "### 记忆 / Memory\n\n- 记得更准。\n- Better memory.\n\n"
        "## 2.0.0\n\n见[说明](docs/x.md)，**很多**改动。后一句。\n\nSee the notes.\n\n"
        "## 1.0.0 - 2026-01-01\n\n### 旧功能\n\n- 旧的一条。\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(handbook, "_CHANGELOG", sample)
    pages.cache_clear()
    sections = _sections(page(HISTORY).body)
    monkeypatch.undo()
    pages.cache_clear()
    assert sections["未发布"] == "- 新的一条，\n  写在两行。"
    assert sections["未发布：记忆"] == "- 记得更准。"
    assert sections["更早的版本"].endswith("- 2.0.0：见说明，很多改动。\n- 1.0.0 - 2026-01-01")


def _check_damage(monkeypatch) -> None:
    # H4: without the files the handbook fails by name instead of answering with nothing.
    monkeypatch.setattr(handbook, "_FOLDER", handbook._FOLDER / "missing")
    pages.cache_clear()
    try:
        with pytest.raises(FileNotFoundError):
            pages()
    finally:
        monkeypatch.undo()
        pages.cache_clear()
    assert pages()


async def test_chat_contract_starts_without_the_pages(database, tmp_path, monkeypatch):
    """H4: the application neither needs the pages to start nor reads them for its tools."""

    monkeypatch.setattr(handbook, "_FOLDER", tmp_path / "missing")
    pages.cache_clear()
    app = _application(database, tmp_path)
    try:
        assert await app.main_agent_contract.definitions()
        assert pages.cache_info().misses == 0
    finally:
        await asyncio.wait_for(app.close(), 5)
        monkeypatch.undo()
        pages.cache_clear()


def _write_artifact(product: LiveProduct, questions: list[dict[str, str]]) -> None:
    explained: dict[str, list[str]] = {name: [] for name in sorted(product.required())}
    for item in (item for item in pages() if item.name != HISTORY):
        for name in sorted(set().union(*map(product.resolve, SPAN.findall(item.body)))):
            if name in explained:
                explained[name].append(item.name)
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    result = {
        "commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True, cwd=ROOT
        ).strip(),
        "scenarios_passed": list(SCENARIOS),
        "all_scenarios_passed": True,
        "pages": {item.name: {"kind": item.kind, "characters": len(item.body)} for item in pages()},
        "directory": _directory().splitlines(),
        "directory_characters": len(_directory()),
        "questions": len(questions),
        "explained_by": explained,
    }
    ARTIFACT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


async def test_everyday_search_against_the_shipped_catalog(database, tmp_path):
    """H9: a page is buried by the real commands/settings or search returns an oversized reply.

    Record actual results, including misses. A hit-rate target does not decide correctness.
    """
    from yuki.admin.models import AdminActor
    from yuki.services.commands.results import Caller

    app = _application(database, tmp_path)
    caller = Caller(
        AdminActor(user_id="", is_superuser=False, trigger_message_id="", conversation_key=""),
        None,
    )
    rows = []
    try:
        commands = app.command_service.management.commands
        for item in json.loads(QUESTIONS.read_text(encoding="utf-8")):
            answer = await commands.answer(f"search {item['question']}", caller)
            assert len(answer) <= 1200, item
            choices = re.findall(
                r"^(?:全文：)?(manual [^：\n]+|help [^：\n]+|config get [^：\n]+)"
                r"(?:：|$)",
                answer,
                re.MULTILINE,
            )
            expected = f"manual {item['page']}"
            place = choices.index(expected) + 1 if expected in choices else None
            rows.append({**item, "rank": place, "choices": choices})
        result = {
            "total": len(rows),
            "first": sum(row["rank"] == 1 for row in rows),
            "top_three": sum(row["rank"] in (1, 2, 3) for row in rows),
            "results": rows,
        }
        ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
        ARTIFACT.with_name("search.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    finally:
        await app.close()
