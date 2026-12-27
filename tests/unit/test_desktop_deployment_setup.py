"""The desktop uses real setup persistence and does not overwrite an installation."""

import tomllib
from pathlib import Path

import pytest

from yuki.admin.config_files import ConfigFileService
from yuki.deployment_setup import service
from yuki.deployment_setup.desktop import DesktopConfiguration, configure
from yuki.deployment_setup.service import EnvironmentDocument, SetupPaths
from yuki.model_runtime.profiles import parse_model_profile_catalog

pytestmark = pytest.mark.usefixtures("no_vendor_is_asked")


def test_desktop_setup_prepares_app_only_without_platform_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).resolve().parents[2]
    (tmp_path / ".env.example").write_bytes((root / ".env.example").read_bytes())
    (tmp_path / "config").mkdir()
    (tmp_path / "config/SOUL.md").write_bytes((root / "config/SOUL.md").read_bytes())
    monkeypatch.chdir(tmp_path)
    body = DesktopConfiguration(
        protocol="chat_completions",
        base_url="http://host.docker.internal:12345/v1",
        api_key="isolated-local-test",
        model="local-test-model",
    )
    paths = SetupPaths(tmp_path)
    assert configure(paths, body)["configured"] is True
    environment = EnvironmentDocument.load(paths).values()
    assert environment["COMPOSE_PROFILES"] == ""
    assert environment["ONEBOT_ACCESS_TOKEN"] == ""
    assert "TELEGRAM_BOT_TOKEN" not in environment
    assert "FEISHU_APP_ID" not in environment and "FEISHU_APP_SECRET" not in environment
    assert environment["LLM_MODEL"] == "local-test-model"
    assert "isolated-local-test" not in paths.model_profiles.read_text("utf-8")
    assert len(environment["YUKI_CONTROL_OPERATOR_TOKEN"]) >= 32
    assert paths.soul.read_bytes() == paths.soul_template.read_bytes()

    before = {path: path.read_bytes() for path in (paths.env, paths.model_profiles, paths.soul)}
    changed = body.model_copy(update={"model": "must-not-replace-existing"})
    assert configure(paths, changed)["preserved"] is True
    assert {path: path.read_bytes() for path in before} == before


# A one-click install gets what Yuki can do, not a reduced one. Failure cases, written first:
#   D1  scheduled tasks and Yuki's own subtasks are switched off in the new installation;
#   D2  search and page reading are saved as disabled;
#   D3  a relay or an unknown vendor searches inside the chat request and refuses all of it;
#   D4  the search connection fails catalog validation or needs a key the user never entered.
@pytest.mark.parametrize(
    "provider,protocol,base_url,search",
    [
        ("deepseek", "chat_completions", "https://api.deepseek.com/v1", "bridge"),
        ("gemini", "gemini", "https://generativelanguage.googleapis.com/v1beta", "bridge"),
        ("anthropic", "anthropic_messages", "https://api.anthropic.com/v1/", "bridge"),
        ("anthropic", "anthropic_messages", "https://relay.example/v1", "bridge"),
        ("openai", "responses", "https://relay.example/v1", "bridge"),
        ("qwen", "chat_completions", "https://dashscope.aliyuncs.com/compatible-mode/v1", "bridge"),
        (None, "chat_completions", "http://host.docker.internal:12345/v1", "bridge"),
        ("groq", "chat_completions", "https://api.groq.com/openai/v1", None),
    ],
)
def test_desktop_setup_installs_the_full_yuki(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str | None,
    protocol: str,
    base_url: str,
    search: str | None,
) -> None:
    root = Path(__file__).resolve().parents[2]
    (tmp_path / ".env.example").write_bytes((root / ".env.example").read_bytes())
    (tmp_path / "config").mkdir()
    (tmp_path / "config/SOUL.md").write_bytes((root / "config/SOUL.md").read_bytes())
    monkeypatch.chdir(tmp_path)
    paths = SetupPaths(tmp_path)
    configure(
        paths,
        DesktopConfiguration(
            protocol=protocol,  # type: ignore[arg-type]
            base_url=base_url,
            api_key="isolated-local-test",
            model="local-test-model",
            provider=provider,
        ),
    )
    environment = EnvironmentDocument.load(paths).values()
    assert environment["AUTOMATION_ENABLED"] == environment["SUBAGENTS_ENABLED"] == "true"
    assert environment["WEB_MODE"] == "native"
    text = paths.model_profiles.read_text("utf-8")
    assert "search_mode" not in tomllib.loads(text)["profiles"]["primary_agent"]
    catalog = parse_model_profile_catalog(text, environment=environment)
    assert catalog.profiles["primary_agent"].search_mode == search


@pytest.mark.parametrize("interrupted_file", ["model_profiles.toml", ".env"])
def test_desktop_setup_resumes_interrupted_first_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted_file: str
) -> None:
    root = Path(__file__).resolve().parents[2]
    (tmp_path / ".env.example").write_bytes((root / ".env.example").read_bytes())
    (tmp_path / "config").mkdir()
    (tmp_path / "config/SOUL.md").write_bytes((root / "config/SOUL.md").read_bytes())
    monkeypatch.chdir(tmp_path)
    paths = SetupPaths(tmp_path)
    body = DesktopConfiguration(
        protocol="chat_completions", base_url="http://localhost:12345/v1", model="local"
    )
    write = service._atomic_write
    replace_file = ConfigFileService._replace

    def interrupted(path: Path, content: bytes, *, private: bool) -> None:
        if path.name == interrupted_file:
            raise SystemExit("process interrupted")
        write(path, content, private=private)

    def interrupted_model(path: Path, original: bytes | None, content: bytes) -> int:
        if path.name == interrupted_file:
            raise SystemExit("process interrupted")
        return replace_file(path, original, content)

    monkeypatch.setattr(service, "_atomic_write", interrupted)
    monkeypatch.setattr(ConfigFileService, "_replace", staticmethod(interrupted_model))
    with pytest.raises(SystemExit, match="process interrupted"):
        configure(paths, body)
    assert not paths.env.exists()
    policy_path = tmp_path / "config/control-operators.toml"
    # The model file is saved first; interrupted there, nothing else was written.
    assert policy_path.exists() is (interrupted_file == ".env")
    original_policy = policy_path.read_bytes() if policy_path.exists() else None
    original_profiles = paths.model_profiles.read_bytes() if paths.model_profiles.exists() else None
    monkeypatch.setattr(service, "_atomic_write", write)
    monkeypatch.setattr(ConfigFileService, "_replace", staticmethod(replace_file))
    assert configure(paths, body)["configured"] is True
    if original_policy is not None:
        assert policy_path.read_bytes() == original_policy
    if original_profiles is not None:
        assert paths.model_profiles.read_bytes() == original_profiles
    environment = EnvironmentDocument.load(paths).values()
    assert len(environment["YUKI_CONTROL_OPERATOR_TOKEN"]) >= 32
    assert tomllib.loads(paths.model_profiles.read_text("utf-8"))["profiles"]
    assert configure(paths, body)["preserved"] is True


def test_interrupted_operator_setup_reuses_supplied_token(tmp_path: Path) -> None:
    paths = SetupPaths(tmp_path)
    environment: dict[str, str] = {}
    policy = service.prepare_operator_configuration(paths, environment)
    assert policy is not None
    policy_path = tmp_path / environment["CONTROL_OPERATORS_FILE"]
    policy_path.parent.mkdir()
    policy_path.write_text(policy, encoding="utf-8")
    token = environment["YUKI_CONTROL_OPERATOR_TOKEN"]
    retry = {"YUKI_CONTROL_OPERATOR_TOKEN": token}
    assert service.prepare_operator_configuration(paths, retry) is None
    assert retry["YUKI_CONTROL_OPERATOR_TOKEN"] == token
    assert policy_path.read_text("utf-8") == policy
