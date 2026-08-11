import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from material_agent.agent import AgentRuntime
from material_agent.config import Settings
from material_agent.schemas import MaterialToolResult
from material_agent.sessions import SessionStore
from material_agent.skills import SkillRegistry
from material_agent.tools import (
    LoadSkillTool,
    MaterialBackend,
    MaterialQueryTool,
    NormalizeMaterialCodeTool,
    ToolContext,
    ToolRegistry,
)


SKILL_ROOT = Path(__file__).resolve().parents[1] / "material_agent" / "resources" / "skills"


class FakeBackend(MaterialBackend):
    async def query(self, *, question, operation, history=None):
        return MaterialToolResult(ok=True, operation=operation, answer="物料查询完成")


def test_skill_registry_exposes_only_metadata_until_load():
    registry = SkillRegistry(SKILL_ROOT)
    assert registry.names() == [
        "material-bom-review",
        "material-code-correction",
        "material-code-generation",
        "material-doc-search",
        "material-query",
    ]
    catalog = registry.catalog()
    assert set(catalog[0]) == {"name", "description"}
    assert "instructions" not in json.dumps(catalog, ensure_ascii=False)
    loaded = registry.load("material-code-correction")
    assert "normalize_material_code" in loaded.instructions


def test_load_skill_updates_task_state_and_emits_friendly_event():
    registry = SkillRegistry(SKILL_ROOT)
    tool = LoadSkillTool(registry, max_skills_per_task=2)
    loaded_skills = set()
    events = []

    async def publish(event):
        events.append(event)

    context = ToolContext(
        session_id="session-1",
        task_id="task-1",
        publish_event=publish,
        loaded_skills=loaded_skills,
    )
    result = asyncio.run(tool.execute("material-code-correction", context=context))
    assert result["ok"] is True
    assert result["instructions"]
    assert loaded_skills == {"material-code-correction"}
    assert events[0]["type"] == "skill_loaded"
    assert events[0]["title"].startswith("已加载：")

    repeated = asyncio.run(tool.execute("material-code-correction", context=context))
    assert repeated["already_loaded"] is True
    assert len(events) == 1

    second = asyncio.run(tool.execute("material-query", context=context))
    assert second["ok"] is True
    rejected = asyncio.run(tool.execute("material-doc-search", context=context))
    assert rejected["ok"] is False
    assert rejected["error_code"] == "skill_limit_reached"
    assert loaded_skills == {"material-code-correction", "material-query"}


def test_skill_aware_registry_blocks_business_tool_until_skill_is_loaded():
    registry = ToolRegistry(enforce_skill_loading=True)
    registry.register(NormalizeMaterialCodeTool())
    loaded_skills = set()
    context = ToolContext(session_id="session-1", loaded_skills=loaded_skills)

    blocked = asyncio.run(
        registry.execute(
            "normalize_material_code",
            {"code": "ACQ20*50S"},
            context=context,
        )
    )
    assert blocked["error_code"] == "skill_required"
    assert blocked["required_skills"] == ["material-code-correction"]

    loaded_skills.add("material-code-correction")
    allowed = asyncio.run(
        registry.execute(
            "normalize_material_code",
            {"code": "ACQ20*50S"},
            context=context,
        )
    )
    assert allowed["ok"] is True


def test_agent_can_load_skill_then_execute_business_tool():
    class FakeToolCall:
        def __init__(self, call_id, name, arguments):
            self.id = call_id
            self.function = SimpleNamespace(name=name, arguments=json.dumps(arguments))

        def model_dump(self, exclude_none=True):
            return {
                "id": self.id,
                "type": "function",
                "function": {
                    "name": self.function.name,
                    "arguments": self.function.arguments,
                },
            }

    class FakeCompletions:
        def __init__(self):
            self.calls = 0

        async def create(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                tool_calls = [
                    FakeToolCall(
                        "call-skill",
                        "load_skill",
                        {"skill_name": "material-query"},
                    )
                ]
                message = SimpleNamespace(content=None, tool_calls=tool_calls)
            elif self.calls == 2:
                tool_calls = [
                    FakeToolCall(
                        "call-query",
                        "query_material",
                        {"question": "SFD800 是什么？"},
                    )
                ]
                message = SimpleNamespace(content=None, tool_calls=tool_calls)
            else:
                message = SimpleNamespace(content="物料查询完成", tool_calls=[])
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    skill_registry = SkillRegistry(SKILL_ROOT)
    registry = ToolRegistry(enforce_skill_loading=True)
    registry.register(LoadSkillTool(skill_registry, max_skills_per_task=2))
    registry.register(MaterialQueryTool("query_material", FakeBackend()))
    runtime = AgentRuntime(
        settings=Settings(agent_api_key="test"),
        client=SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions())),
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="test skill catalog",
    )
    events = []

    async def scenario():
        async def emit(event):
            events.append(event)

        return await runtime.chat(
            "SFD800 是什么？",
            session_id="session-1",
            task_id="task-1",
            emit=emit,
        )

    response = asyncio.run(scenario())
    assert response.answer == "物料查询完成"
    assert [item.name for item in response.toolTrace] == ["load_skill", "query_material"]
    assert all(item.ok for item in response.toolTrace)
    assert any(event["type"] == "skill_loaded" for event in events)
