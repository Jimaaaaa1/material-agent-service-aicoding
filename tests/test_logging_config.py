import logging

from material_agent.config import Settings
from material_agent.logging_config import configure_logging


def _flush_handlers() -> None:
    for handler in logging.getLogger().handlers:
        handler.flush()


def test_logging_splits_important_and_detail_files(tmp_path):
    all_log = tmp_path / "all.log"
    important_log = tmp_path / "important.log"
    detail_log = tmp_path / "detail.log"
    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        log_file_path=all_log,
        log_important_file_path=important_log,
        log_detail_file_path=detail_log,
    )
    configure_logging(settings)

    agent_logger = logging.getLogger("material_agent.agent")
    http_logger = logging.getLogger("httpx")
    agent_logger.info(
        "Agent tool call completed",
        extra={"task_id": "task-1", "tool_name": "query_material"},
    )
    http_logger.info("HTTP Request: POST http://127.0.0.1:8080")
    agent_logger.warning("Agent turn stopped after reaching tool safety limit")
    _flush_handlers()

    all_text = all_log.read_text(encoding="utf-8")
    important_text = important_log.read_text(encoding="utf-8")
    detail_text = detail_log.read_text(encoding="utf-8")

    assert "Agent tool call completed" in all_text
    assert "HTTP Request" in all_text
    assert "Agent tool call completed" in important_text
    assert "tool safety limit" in important_text
    assert "HTTP Request" not in important_text
    assert "HTTP Request" in detail_text
    assert "Agent tool call completed" not in detail_text
