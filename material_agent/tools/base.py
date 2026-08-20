from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Awaitable, Callable


ToolEventPublisher = Callable[[dict[str, Any]], Awaitable[None]]


def _safe_error_message(exc: Exception, *, limit: int = 300) -> str:
    text = str(exc).replace("\r", " ").replace("\n", " ").strip()
    if not text:
        text = type(exc).__name__
    return text if len(text) <= limit else f"{text[:limit]}..."


@dataclass(frozen=True)
class ToolContext:
    """Runtime-only tool metadata that is never exposed to the model."""

    session_id: str
    task_id: str = ""
    publish_event: ToolEventPublisher | None = None
    loaded_skills: set[str] | None = None

    async def publish(
        self,
        event_type: str,
        *,
        title: str,
        description: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        if self.publish_event is None:
            return
        await self.publish_event(
            {
                "type": event_type,
                "title": title,
                "description": description,
                "data": data or {},
            }
        )


class Tool(ABC):
    name: str
    description: str
    parameters: dict[str, Any]

    @abstractmethod
    async def execute(
        self,
        *,
        context: ToolContext | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def definition(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    async def aclose(self) -> None:
        return None

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return set()


class ToolRegistry:
    def __init__(self, *, enforce_skill_loading: bool = False) -> None:
        self._registered_tools: dict[str, Tool] = {}
        self.enforce_skill_loading = enforce_skill_loading

    def register(self, tool: Tool) -> None:
        if tool.name in self._registered_tools:
            raise ValueError(f"duplicate tool: {tool.name}")
        self._registered_tools[tool.name] = tool

    def definitions(self) -> list[dict[str, Any]]:
        return [tool.definition() for tool in self._registered_tools.values()]

    def names(self) -> list[str]:
        return list(self._registered_tools)

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        tool = self._registered_tools.get(name)
        if tool is None:
            return {
                "ok": False,
                "error_code": "unknown_tool",
                "error_message": f"未知工具 {name}，可用工具：{', '.join(self.names())}",
            }
        try:
            if self.enforce_skill_loading:
                required = tool.required_skills(arguments)
                loaded = context.loaded_skills if context and context.loaded_skills is not None else set()
                if required and required.isdisjoint(loaded):
                    return {
                        "ok": False,
                        "error_code": "skill_required",
                        "error_message": "执行该工具前必须先加载相关 Skill",
                        "required_skills": sorted(required),
                        "loaded_skills": sorted(loaded),
                    }
            return await tool.execute(context=context, **arguments)
        except TypeError as exc:
            return {
                "ok": False,
                "error_code": "invalid_tool_arguments",
                "error_message": _safe_error_message(exc),
            }
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "tool_execution_error",
                "error_message": _safe_error_message(exc),
            }

    async def aclose(self) -> None:
        for tool in self._registered_tools.values():
            await tool.aclose()
