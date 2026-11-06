import asyncio

import pytest

from material_agent.agent import AgentRuntime
from material_agent.config import Settings


def test_remote_model_requires_api_key():
    settings = Settings(
        _env_file=None,
        agent_deployment_mode="remote",
        agent_api_key="",
    )
    with pytest.raises(RuntimeError, match="AGENT_API_KEY"):
        settings.validate_runtime()


def test_local_model_allows_empty_api_key():
    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        agent_api_key="",
        agent_base_url="http://127.0.0.1:8000/v1",
    )
    settings.validate_runtime()
    assert settings.agent_client_api_key == "local-no-key"


def test_remote_fallback_requires_own_api_key():
    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        agent_api_key="",
        agent_fallback_deployment_mode="remote",
        agent_fallback_model="deepseek-v4-flash",
        agent_fallback_base_url="https://api.deepseek.com",
        agent_fallback_api_key="",
    )
    with pytest.raises(RuntimeError, match="AGENT_FALLBACK_API_KEY"):
        settings.validate_runtime()


def test_local_fallback_allows_empty_api_key():
    settings = Settings(
        _env_file=None,
        agent_deployment_mode="remote",
        agent_api_key="primary-key",
        agent_fallback_deployment_mode="local",
        agent_fallback_model="material-qwen",
        agent_fallback_base_url="http://127.0.0.1:8001/v1",
        agent_fallback_api_key="",
    )
    settings.validate_runtime()
    assert settings.agent_fallback_client_api_key == "local-no-key"


def test_production_requires_service_api_key():
    settings = Settings(
        _env_file=None,
        app_env="production",
        agent_deployment_mode="local",
        service_api_key="",
    )
    with pytest.raises(RuntimeError, match="SERVICE_API_KEY"):
        settings.validate_runtime()


def test_runtime_builds_for_keyless_local_model(tmp_path):
    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        agent_api_key="",
        agent_base_url="http://127.0.0.1:8000/v1",
        session_storage_dir=tmp_path,
    )
    runtime = AgentRuntime.build(settings)
    assert runtime.client.api_key == "local-no-key"
    assert runtime.registry.names() == [
        "load_skill",
        "parse_bom_table",
        "validate_bom_basics",
        "normalize_material_codes_batch",
        "query_material_batch",
        "query_erp_inventory_batch",
        "review_bom_rules",
        "normalize_material_code",
        "search_material_docs",
        "validate_code_result",
        "validate_code_generation_result",
        "query_material",
        "query_code",
        "query_erp_inventory",
    ]
    assert runtime.skill_registry is not None
    assert "可用 Skills（仅摘要）" in runtime.system_prompt
    assert "# 物料编码纠错" not in runtime.system_prompt
    asyncio.run(runtime.aclose())


def test_skill_body_must_fit_inside_tool_result_limit():
    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        agent_tool_result_max_chars=5000,
        agent_skill_max_chars=4500,
    )
    with pytest.raises(RuntimeError, match="AGENT_SKILL_MAX_CHARS"):
        settings.validate_runtime()


def test_material_search_endpoint_is_normalized():
    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        material_api_base_url="http://127.0.0.1:8080/",
        material_search_api_path="api/v1/searchMaterialDocs",
    )
    assert settings.material_search_endpoint == "http://127.0.0.1:8080/api/v1/searchMaterialDocs"
