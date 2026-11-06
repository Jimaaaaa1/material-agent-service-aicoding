from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Runtime settings. Secrets are intentionally environment-only."""

    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env", Path.cwd() / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "plain"] = "json"
    log_file_path: Path = Path("./log/material_agent.log")
    log_important_file_path: Path = Path("./log/material_agent_important.log")
    log_detail_file_path: Path = Path("./log/material_agent_detail.log")
    log_file_max_bytes: int = Field(default=10_000_000, ge=100_000, le=1_000_000_000)
    log_file_backup_count: int = Field(default=10, ge=1, le=100)

    # remote: 公网/第三方 OpenAI-compatible API，必须配置密钥。
    # local: 内网或本机 OpenAI-compatible 服务，允许使用空密钥。
    agent_deployment_mode: Literal["remote", "local"] = "local"
    agent_model: str = "material-qwen"
    agent_base_url: str = "http://127.0.0.1:8001/v1"
    agent_api_key: str = ""
    agent_temperature: float = Field(default=0.1, ge=0.0, le=2.0)
    agent_max_tokens: int = Field(default=4096, ge=128, le=32768)
    agent_max_tool_rounds: int = Field(default=6, ge=1, le=20)
    agent_max_tool_calls_per_task: int = Field(default=6, ge=1, le=100)
    agent_empty_response_retries: int = Field(default=2, ge=0, le=5)
    agent_tool_result_max_chars: int = Field(default=12000, ge=1000, le=100000)
    agent_context_max_chars: int = Field(default=80000, ge=8000, le=500000)
    agent_request_timeout: float = Field(default=180.0, gt=0, le=1800)
    agent_max_concurrency: int = Field(default=8, ge=1, le=256)
    agent_event_queue_size: int = Field(default=100, ge=10, le=10000)
    agent_sse_heartbeat_seconds: float = Field(default=15.0, ge=1.0, le=120.0)
    agent_stream_model_response: bool = True
    agent_stream_empty_fallback_to_non_stream: bool = True
    agent_expose_reasoning: bool = False
    agent_max_skills_per_task: int = Field(default=2, ge=1, le=5)
    agent_skill_max_chars: int = Field(default=8000, ge=1000, le=50000)
    agent_intent_router_mode: Literal["rule", "hybrid"] = "hybrid"
    agent_intent_router_threshold: float = Field(default=0.8, ge=0.0, le=1.0)
    agent_fallback_deployment_mode: Literal["remote", "local"] = "remote"
    agent_fallback_model: str = ""
    agent_fallback_base_url: str = ""
    agent_fallback_api_key: str = ""

    material_api_base_url: str = "http://127.0.0.1:8080"
    material_api_key: str = ""
    # retrieval is the normal Agent path. static/stream are legacy generated-answer
    # compatibility modes for old /api/v1/queryMaterial* services.
    material_api_mode: Literal["static", "stream", "retrieval"] = "retrieval"
    material_api_timeout: float = Field(default=180.0, gt=0)
    material_api_connect_timeout: float = Field(default=10.0, gt=0, le=120)
    material_api_retries: int = Field(default=1, ge=0, le=5)
    material_search_api_path: str = "/api/v1/searchMaterialDocs"
    material_search_max_content_chars: int = Field(default=1200, ge=200, le=20000)
    material_search_max_top_k: int = Field(default=8, ge=1, le=20)

    erp_inventory_endpoint: str = "http://192.168.96.139:8029/lak/open/tanaka/previewInventory"
    erp_inventory_default_limit: int = Field(default=2000, ge=1, le=5000)
    erp_inventory_timeout: float = Field(default=30.0, gt=0, le=300)
    erp_inventory_connect_timeout: float = Field(default=10.0, gt=0, le=120)
    erp_inventory_retries: int = Field(default=1, ge=0, le=5)

    session_max_messages: int = Field(default=20, ge=2, le=100)
    session_event_max_bytes: int = Field(default=10_000_000, ge=100_000, le=1_000_000_000)
    session_storage_dir: Path = Path("./runtime/sessions")
    service_api_key: str = ""

    @property
    def agent_client_api_key(self) -> str:
        """OpenAI SDK always expects a value; local servers commonly do not validate it."""
        if self.agent_api_key.strip():
            return self.agent_api_key.strip()
        if self.agent_deployment_mode == "local":
            return "local-no-key"
        raise RuntimeError("远程模型模式必须配置 AGENT_API_KEY")

    @property
    def agent_fallback_client_api_key(self) -> str:
        if self.agent_fallback_api_key.strip():
            return self.agent_fallback_api_key.strip()
        if self.agent_fallback_deployment_mode == "local":
            return "local-no-key"
        raise RuntimeError("远程备用模型模式必须配置 AGENT_FALLBACK_API_KEY")

    def validate_runtime(self) -> None:
        """Fail closed for settings that would make a deployment unsafe or unusable."""
        _ = self.agent_client_api_key
        if self.agent_fallback_model.strip():
            _ = self.agent_fallback_client_api_key
            if not (self.agent_fallback_base_url or self.agent_base_url):
                raise RuntimeError("备用模型必须配置 AGENT_FALLBACK_BASE_URL 或 AGENT_BASE_URL")
        if self.agent_skill_max_chars > self.agent_tool_result_max_chars - 1000:
            raise RuntimeError(
                "AGENT_SKILL_MAX_CHARS 必须至少比 AGENT_TOOL_RESULT_MAX_CHARS 小 1000"
            )
        if self.app_env == "production" and not self.service_api_key.strip():
            raise RuntimeError("生产环境必须配置 SERVICE_API_KEY")

    @property
    def material_endpoint(self) -> str:
        if self.material_api_mode == "retrieval":
            return self.material_search_endpoint
        suffix = (
            "/api/v1/queryMaterialStream"
            if self.material_api_mode == "stream"
            else "/api/v1/queryMaterial"
        )
        return f"{self.material_api_base_url.rstrip('/')}{suffix}"

    @property
    def material_search_endpoint(self) -> str:
        path = self.material_search_api_path.strip()
        if not path.startswith("/"):
            path = f"/{path}"
        return f"{self.material_api_base_url.rstrip('/')}{path}"

    @field_validator(
        "session_storage_dir",
        "log_file_path",
        "log_important_file_path",
        "log_detail_file_path",
        mode="after",
    )
    @classmethod
    def resolve_project_paths(cls, value: Path) -> Path:
        return value if value.is_absolute() else (Path.cwd() / value).resolve()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
