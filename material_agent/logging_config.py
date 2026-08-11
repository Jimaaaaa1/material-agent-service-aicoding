from __future__ import annotations

import json
import logging
import logging.config
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


_RESERVED_RECORD_KEYS = {
    "args",
    "asctime",
    "created",
    "exc_info",
    "exc_text",
    "filename",
    "funcName",
    "levelname",
    "levelno",
    "lineno",
    "module",
    "msecs",
    "message",
    "msg",
    "name",
    "pathname",
    "process",
    "processName",
    "relativeCreated",
    "stack_info",
    "thread",
    "threadName",
}


class JsonFormatter(logging.Formatter):
    """Small dependency-free JSON formatter for service logs."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "line": record.lineno,
        }
        for key, value in record.__dict__.items():
            if key not in _RESERVED_RECORD_KEYS and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class ImportantLogFilter(logging.Filter):
    """Keep operationally useful records in a compact file."""

    IMPORTANT_MESSAGES = {
        "Agent stream request accepted",
        "Agent stream request completed",
        "Agent turn started",
        "Agent turn completed",
        "Agent model response received",
        "Agent final answer model call completed",
        "Agent tool call started",
        "Agent tool call completed",
        "Agent turn stopped after reaching tool safety limit",
        "Agent skipped remaining tool calls after reaching max total tool calls",
        "Agent runtime error",
        "Streaming agent request failed",
        "Material Agent service started",
        "Material Agent service stopping",
    }
    IMPORTANT_EVENTS = {
        "turn_started",
        "skill_loaded",
        "tool_call",
        "tool_result",
        "final",
        "error",
        "bom_parsed",
        "bom_validation_completed",
        "bom_codes_normalized",
        "bom_material_query_started",
        "bom_material_query_completed",
        "bom_review_completed",
        "material_query_completed",
        "validation_completed",
    }

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        if record.getMessage() in self.IMPORTANT_MESSAGES:
            return True
        event_type = getattr(record, "event_type", None)
        return event_type in self.IMPORTANT_EVENTS


class NonImportantLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not ImportantLogFilter().filter(record)


def configure_logging(settings: Any) -> None:
    level = str(getattr(settings, "log_level", "INFO")).upper()
    log_format = str(getattr(settings, "log_format", "json")).lower()
    log_file_path = Path(getattr(settings, "log_file_path", "./log/material_agent.log"))
    important_file_path = Path(
        getattr(settings, "log_important_file_path", "./log/material_agent_important.log")
    )
    detail_file_path = Path(
        getattr(settings, "log_detail_file_path", "./log/material_agent_detail.log")
    )
    for path in {log_file_path, important_file_path, detail_file_path}:
        path.parent.mkdir(parents=True, exist_ok=True)

    formatter: dict[str, Any]
    if log_format == "plain":
        formatter = {
            "format": "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        }
    else:
        formatter = {
            "()": "material_agent.logging_config.JsonFormatter",
        }

    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {"default": formatter},
            "filters": {
                "important": {
                    "()": "material_agent.logging_config.ImportantLogFilter",
                },
                "non_important": {
                    "()": "material_agent.logging_config.NonImportantLogFilter",
                },
            },
            "handlers": {
                "console": {
                    "class": "logging.StreamHandler",
                    "formatter": "default",
                },
                "file_all": {
                    "class": "logging.handlers.RotatingFileHandler",
                    "formatter": "default",
                    "filename": str(log_file_path),
                    "maxBytes": int(getattr(settings, "log_file_max_bytes", 10_000_000)),
                    "backupCount": int(getattr(settings, "log_file_backup_count", 10)),
                    "encoding": "utf-8",
                },
                "file_important": {
                    "class": "logging.handlers.RotatingFileHandler",
                    "formatter": "default",
                    "filename": str(important_file_path),
                    "maxBytes": int(getattr(settings, "log_file_max_bytes", 10_000_000)),
                    "backupCount": int(getattr(settings, "log_file_backup_count", 10)),
                    "encoding": "utf-8",
                    "filters": ["important"],
                },
                "file_detail": {
                    "class": "logging.handlers.RotatingFileHandler",
                    "formatter": "default",
                    "filename": str(detail_file_path),
                    "maxBytes": int(getattr(settings, "log_file_max_bytes", 10_000_000)),
                    "backupCount": int(getattr(settings, "log_file_backup_count", 10)),
                    "encoding": "utf-8",
                    "filters": ["non_important"],
                },
            },
            "root": {
                "handlers": ["console", "file_all", "file_important", "file_detail"],
                "level": level,
            },
            "loggers": {
                "material_agent": {
                    "level": level,
                    "propagate": True,
                },
                "uvicorn": {
                    "level": level,
                    "propagate": True,
                },
            },
        }
    )
