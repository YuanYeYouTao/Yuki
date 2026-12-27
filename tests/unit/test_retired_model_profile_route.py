"""A retired task declaration cannot prevent deployed model profiles loading."""

from pathlib import Path

import pytest

from yuki.model_runtime.models import OPTIONAL_TASKS, ModelTask
from yuki.model_runtime.profiles import parse_model_profile_catalog

ENVIRONMENT = {
    "LLM_BASE_URL": "https://model.invalid/v1",
    "LLM_MODEL": "test",
    "LLM_FLASH_BASE_URL": "https://model.invalid/v1",
    "LLM_FLASH_MODEL": "test",
}
EXAMPLE = Path("config/model_profiles.example.toml").read_text()


@pytest.mark.parametrize("retired", ["conversation_compaction", "utility_structured"])
def test_legacy_route_is_ignored_with_one_warning(caplog, retired):
    document = EXAMPLE.replace("[routes]", f'[routes]\n{retired} = "main"')
    catalog = parse_model_profile_catalog(document, environment=ENVIRONMENT)
    assert set(catalog.routes) == set(ModelTask) - OPTIONAL_TASKS
    assert retired not in {task.value for task in catalog.routes}
    assert sum("retired model route" in record.message for record in caplog.records) == 1


def test_legacy_structured_fallback_chain_is_ignored(caplog):
    """An Admin-saved chain for the retired route stays readable after upgrade."""
    document = (
        EXAMPLE.replace("[routes]", '[routes]\nutility_structured = "main"')
        + '\n[fallbacks]\nutility_structured = ["main"]\n'
    )
    catalog = parse_model_profile_catalog(document, environment=ENVIRONMENT)
    assert set(catalog.routes) == set(ModelTask) - OPTIONAL_TASKS
    assert all(not route.fallback_profile_ids for route in catalog.routes.values())
    assert sum("retired model route" in record.message for record in caplog.records) == 1


def test_examples_route_only_live_tasks():
    for name in ("model_profiles.example.toml", "model_profiles.providers.example.toml"):
        text = Path("config", name).read_text()
        assert "utility_structured" not in text
        assert "conversation_compaction" not in text


def test_admin_normalization_drops_retired_route_and_chain():
    """Admin read/save of an upgraded file succeeds and the next save omits the retired task."""
    import tomllib

    from yuki.model_runtime.profiles import normalize_model_profile_document

    document = tomllib.loads(
        EXAMPLE.replace("[routes]", '[routes]\nutility_structured = "background_tasks"')
        + '\n[fallbacks]\nutility_structured = ["primary_agent"]\n'
    )
    normalized = normalize_model_profile_document(document, environment=ENVIRONMENT)
    assert set(normalized["routes"]) == {task.value for task in set(ModelTask) - OPTIONAL_TASKS}
    assert "fallbacks" not in normalized
