import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from material_agent.agent import AgentRuntime, SessionStore
from material_agent.config import Settings
from material_agent.schemas import MaterialToolResult
from material_agent.skills import SkillRegistry
from material_agent.tools import (
    MaterialBackend,
    MaterialQueryTool,
    QueryErpInventoryTool,
    ToolRegistry,
)
from material_agent.tools.base import Tool


class FakeBackend(MaterialBackend):
    async def query(self, *, question, operation, history=None):
        return MaterialToolResult(
            ok=True,
            operation=operation,
            answer="缸径 40 mm",
        )


class FakeToolCall:
    id = "call-1"
    function = SimpleNamespace(
        name="query_material",
        arguments=json.dumps({"question": "ACQJ40X125-30SB"}),
    )

    def model_dump(self, exclude_none=True):
        return {
            "id": self.id,
            "type": "function",
            "function": {
                "name": self.function.name,
                "arguments": self.function.arguments,
            },
        }


class NamedToolCall:
    def __init__(self, name, arguments, call_id="call-1"):
        self.id = call_id
        self.function = SimpleNamespace(
            name=name,
            arguments=json.dumps(arguments),
        )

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
            message = SimpleNamespace(content=None, tool_calls=[FakeToolCall()])
        else:
            assert any(item.get("role") == "tool" for item in kwargs["messages"])
            message = SimpleNamespace(content="该物料缸径为 40 mm。", tool_calls=[])
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class FakeErpBackend:
    async def query(self, *, model, limit):
        return {
            "ok": True,
            "model": model,
            "match_count": 1,
            "summary": {
                "match_count": 1,
                "stock_total": 7.0,
                "available_total": 0.0,
                "warehouses": ["采购零部件仓库"],
                "inventory_statuses": ["可用"],
            },
            "items": [],
            "warnings": [],
        }

    async def aclose(self):
        return None


def test_agent_executes_tool_then_answers():
    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", FakeBackend()))
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=FakeCompletions())
    )
    settings = Settings(agent_api_key="test")
    runtime = AgentRuntime(
        settings=settings,
        client=fake_client,
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="test",
    )
    response = asyncio.run(runtime.chat("解析 ACQJ40X125-30SB"))
    assert response.answer == "该物料缸径为 40 mm。"
    assert response.taskId
    assert response.toolTrace[0].name == "query_material"
    assert response.toolTrace[0].ok is True


def test_agent_requires_current_turn_tool_for_material_query_direct_answer():
    class ReferencedBackend(MaterialBackend):
        async def query(self, *, question, operation, history=None):
            return MaterialToolResult(
                ok=True,
                operation=operation,
                answer="tool evidence",
                references=[
                    {"source": "manual.pdf", "page": 12, "relevance": 90},
                ],
            )

    class DirectThenToolCompletions:
        def __init__(self):
            self.calls = 0

        async def create(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content="未基于本轮资料的直接回答。",
                                tool_calls=[],
                            )
                        )
                    ]
                )
            if self.calls == 2:
                assert "本轮必须先调用" in kwargs["messages"][-1]["content"]
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content=None,
                                tool_calls=[FakeToolCall()],
                            )
                        )
                    ]
                )
            assert any(item.get("role") == "tool" for item in kwargs["messages"])
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="基于本轮资料回答。",
                            tool_calls=[],
                        )
                    )
                ]
            )

    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", ReferencedBackend()))
    completions = DirectThenToolCompletions()
    runtime = AgentRuntime(
        settings=Settings(_env_file=None, agent_deployment_mode="local"),
        client=SimpleNamespace(chat=SimpleNamespace(completions=completions)),
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="test",
    )
    events = []

    async def scenario():
        async def emit(event):
            events.append(event)

        return await runtime.chat("解析 ACQJ40X125-30SB", emit=emit)

    response = asyncio.run(scenario())
    assert response.answer == "基于本轮资料回答。"
    assert [item.name for item in response.toolTrace] == ["query_material"]
    assert [item.source for item in response.sources] == ["manual.pdf"]
    assert "未基于本轮资料的直接回答" not in response.answer
    assert "model_retry" in [item["type"] for item in events]
    assert completions.calls == 3


def test_agent_requires_erp_inventory_before_material_answer_when_registered():
    class MaterialThenDirectThenErpCompletions:
        def __init__(self):
            self.calls = 0
            self.messages_by_call = []

        async def create(self, **kwargs):
            self.calls += 1
            self.messages_by_call.append(kwargs["messages"])
            if self.calls == 1:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content=None,
                                tool_calls=[
                                    NamedToolCall(
                                        "query_material",
                                        {"question": "ACQJ32*50-10S"},
                                        "call-material",
                                    )
                                ],
                            )
                        )
                    ]
                )
            if self.calls == 2:
                assert any(item.get("role") == "tool" for item in kwargs["messages"])
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content="漏查 ERP 的直接回答。",
                                tool_calls=[],
                            )
                        )
                    ]
                )
            if self.calls == 3:
                assert "尚未调用：query_erp_inventory" in kwargs["messages"][-1]["content"]
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content=None,
                                tool_calls=[
                                    NamedToolCall(
                                        "query_erp_inventory",
                                        {"model": "ACQJ32*50-10S"},
                                        "call-erp",
                                    )
                                ],
                            )
                        )
                    ]
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="基于资料和 ERP 库存回答。",
                            tool_calls=[],
                        )
                    )
                ]
            )

    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", FakeBackend()))
    registry.register(QueryErpInventoryTool(FakeErpBackend()))
    completions = MaterialThenDirectThenErpCompletions()
    runtime = AgentRuntime(
        settings=Settings(_env_file=None, agent_deployment_mode="local"),
        client=SimpleNamespace(chat=SimpleNamespace(completions=completions)),
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="test",
    )

    response = asyncio.run(runtime.chat("解析 ACQJ32*50-10S"))

    assert response.answer == "基于资料和 ERP 库存回答。"
    assert [item.name for item in response.toolTrace] == [
        "query_material",
        "query_erp_inventory",
    ]
    assert completions.calls == 4


def test_agent_blocks_material_query_when_model_never_calls_required_tool():
    class DirectOnlyCompletions:
        def __init__(self):
            self.calls = 0

        async def create(self, **kwargs):
            self.calls += 1
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="幻觉式物料解析。",
                            tool_calls=[],
                        )
                    )
                ]
            )

    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", FakeBackend()))
    completions = DirectOnlyCompletions()
    runtime = AgentRuntime(
        settings=Settings(_env_file=None, agent_deployment_mode="local"),
        client=SimpleNamespace(chat=SimpleNamespace(completions=completions)),
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="test",
    )

    response = asyncio.run(runtime.chat("解析 ACQJ40X125-30SB"))

    assert "幻觉式物料解析" not in response.answer
    assert "本轮未取得物料资料" in response.answer
    assert response.toolTrace == []
    assert response.sources == []
    assert response.resultType == "needs_review"
    assert completions.calls == 2


def test_agent_emits_runtime_events():
    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", FakeBackend()))
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    runtime = AgentRuntime(
        settings=Settings(agent_api_key="test"),
        client=fake_client,
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="material test",
    )
    events = []

    async def scenario():
        async def emit(event):
            events.append(event)

        return await runtime.chat("解析 ACQJ40X125-30SB", emit=emit)

    asyncio.run(scenario())
    assert [item["type"] for item in events] == [
        "turn_started",
        "tool_call",
        "material_query_completed",
        "tool_result",
        "final",
    ]
    assert [item["eventId"] for item in events] == [1, 2, 3, 4, 5]
    assert all(item["taskId"] for item in events)
    assert all(item["title"] and item["description"] for item in events)
    assert all(isinstance(item["data"], dict) for item in events)


def test_agent_auto_loads_skill_for_obvious_material_query():
    class RecordingCompletions(FakeCompletions):
        def __init__(self):
            super().__init__()
            self.messages_by_call = []

        async def create(self, **kwargs):
            self.messages_by_call.append(kwargs["messages"])
            return await super().create(**kwargs)

    skill_registry = SkillRegistry(
        Path(__file__).resolve().parents[1] / "material_agent" / "resources" / "skills"
    )
    registry = ToolRegistry(enforce_skill_loading=True)
    registry.register(MaterialQueryTool("query_material", FakeBackend()))
    completions = RecordingCompletions()
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    runtime = AgentRuntime(
        settings=Settings(_env_file=None, agent_deployment_mode="local"),
        client=fake_client,
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="material test",
        skill_registry=skill_registry,
    )
    events = []

    async def scenario():
        async def emit(event):
            events.append(event)

        return await runtime.chat("请解析 ACQJ40X125-30SB", emit=emit)

    response = asyncio.run(scenario())
    assert response.answer == "该物料缸径为 40 mm。"
    assert response.resultType == "success"
    assert "skill_required" not in [item.error_code for item in response.toolTrace]
    assert "skill_loaded" in [item["type"] for item in events]
    skill_event = next(item for item in events if item["type"] == "skill_loaded")
    assert skill_event["data"]["autoLoaded"] is True
    assert skill_event["data"]["skillName"] == "material-query"
    first_call_messages = completions.messages_by_call[0]
    assert first_call_messages[0]["role"] == "system"
    assert sum(item.get("role") == "system" for item in first_call_messages) == 1
    assert "# 自动加载 Skill" in first_call_messages[0]["content"]


def test_agent_falls_back_when_primary_model_fails():
    class FailingCompletions:
        async def create(self, **kwargs):
            raise RuntimeError("primary unavailable")

    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", FakeBackend()))
    runtime = AgentRuntime(
        settings=Settings(agent_api_key="test"),
        client=SimpleNamespace(chat=SimpleNamespace(completions=FailingCompletions())),
        fallback_client=SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions())),
        fallback_model="fallback-model",
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="material test",
    )
    response = asyncio.run(runtime.chat("解析 ACQJ40X125-30SB"))
    assert response.answer == "该物料缸径为 40 mm。"


def test_history_is_trimmed_to_context_budget():
    runtime = AgentRuntime(
        settings=Settings(
            _env_file=None,
            agent_api_key="test",
            agent_context_max_chars=8000,
        ),
        client=SimpleNamespace(),
        registry=ToolRegistry(),
        sessions=SessionStore(20),
        system_prompt="system",
    )
    history = [
        {"role": "user", "content": "old" * 3000},
        {"role": "assistant", "content": "old-answer" * 1000},
        {"role": "user", "content": "recent question"},
        {"role": "assistant", "content": "recent answer"},
    ]
    trimmed = runtime._trim_history(history, "new question")
    assert trimmed == history[-2:]


def test_history_drops_non_conversation_roles():
    runtime = AgentRuntime(
        settings=Settings(
            _env_file=None,
            agent_deployment_mode="local",
            agent_context_max_chars=8000,
        ),
        client=SimpleNamespace(),
        registry=ToolRegistry(),
        sessions=SessionStore(20),
        system_prompt="system",
    )
    history = [
        {"role": "system", "content": "external system"},
        {"role": "user", "content": "previous question"},
        {"role": "assistant", "content": "previous answer"},
    ]

    trimmed = runtime._trim_history(history, "new question")
    assert trimmed == history[1:]


def test_agent_passes_session_context_to_tools():
    class ContextTool(Tool):
        name = "capture_context"
        description = "test"
        parameters = {"type": "object", "properties": {}, "additionalProperties": False}

        def __init__(self):
            self.session_ids = []

        async def execute(self, *, context=None, **kwargs):
            self.session_ids.append(context.session_id if context else None)
            return {"ok": True}

    class ContextToolCall(FakeToolCall):
        function = SimpleNamespace(name="capture_context", arguments="{}")

    class ContextCompletions:
        def __init__(self):
            self.calls = 0

        async def create(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                message = SimpleNamespace(content=None, tool_calls=[ContextToolCall()])
            else:
                message = SimpleNamespace(content="完成。", tool_calls=[])
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    tool = ContextTool()
    registry = ToolRegistry()
    registry.register(tool)
    runtime = AgentRuntime(
        settings=Settings(agent_api_key="test"),
        client=SimpleNamespace(chat=SimpleNamespace(completions=ContextCompletions())),
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="test",
    )
    response = asyncio.run(
        runtime.chat("test", session_id="session-context", task_id="task-context")
    )
    assert response.answer == "完成。"
    assert tool.session_ids == ["session-context"]
    assert response.taskId == "task-context"


def test_agent_max_round_answer_reports_tool_trace_count():
    class LoopingCompletions:
        async def create(self, **kwargs):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=[FakeToolCall()]))])

    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", FakeBackend()))
    runtime = AgentRuntime(
        settings=Settings(
            _env_file=None,
            agent_deployment_mode="local",
            agent_max_tool_rounds=2,
        ),
        client=SimpleNamespace(chat=SimpleNamespace(completions=LoopingCompletions())),
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="test",
    )

    response = asyncio.run(runtime.chat("解析 ACQJ40X125-30SB"))
    assert response.resultType == "error"
    assert len(response.toolTrace) == 2
    assert "2 轮" in response.answer
    assert "已执行 2 次工具调用" in response.answer


def test_agent_synthesizes_final_answer_after_max_rounds():
    class FinalizingCompletions:
        def __init__(self):
            self.calls = 0

        async def create(self, **kwargs):
            self.calls += 1
            if "tools" not in kwargs:
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="基于已有结果给出最终答复。", tool_calls=[]))]
                )
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=[FakeToolCall()]))])

    completions = FinalizingCompletions()
    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", FakeBackend()))
    runtime = AgentRuntime(
        settings=Settings(
            _env_file=None,
            agent_deployment_mode="local",
            agent_max_tool_rounds=2,
        ),
        client=SimpleNamespace(chat=SimpleNamespace(completions=completions)),
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="test",
    )

    response = asyncio.run(runtime.chat("解析 ACQJ40X125-30SB"))
    assert response.answer == "基于已有结果给出最终答复。"
    assert response.resultType == "needs_review"
    assert len(response.toolTrace) == 2
    assert completions.calls == 3


def test_agent_limits_total_tool_calls_when_model_batches_calls():
    class NumberedToolCall(FakeToolCall):
        def __init__(self, index):
            self.id = f"call-{index}"
            self.function = SimpleNamespace(
                name="query_material",
                arguments=json.dumps({"question": f"ACQJ{index}"}),
            )

    class BatchedCompletions:
        async def create(self, **kwargs):
            message = SimpleNamespace(
                content=None,
                tool_calls=[NumberedToolCall(index) for index in range(5)],
            )
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", FakeBackend()))
    runtime = AgentRuntime(
        settings=Settings(
            _env_file=None,
            agent_deployment_mode="local",
            agent_max_tool_rounds=6,
            agent_max_tool_calls_per_task=3,
        ),
        client=SimpleNamespace(chat=SimpleNamespace(completions=BatchedCompletions())),
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="test",
    )

    response = asyncio.run(runtime.chat("批量解析多个物料"))
    assert response.resultType == "error"
    assert len(response.toolTrace) == 3
    assert "最多 3 次" in response.answer
    assert "已执行 3 次" in response.answer


def test_session_id_controls_history_and_task_id_identifies_one_turn():
    class RecordingCompletions:
        def __init__(self):
            self.messages_by_call = []

        async def create(self, **kwargs):
            self.messages_by_call.append(kwargs["messages"])
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="本轮回答。", tool_calls=[]))])

    completions = RecordingCompletions()
    runtime = AgentRuntime(
        settings=Settings(_env_file=None, agent_deployment_mode="local"),
        client=SimpleNamespace(chat=SimpleNamespace(completions=completions)),
        registry=ToolRegistry(),
        sessions=SessionStore(20),
        system_prompt="test",
    )

    async def scenario():
        first = await runtime.chat("第一轮问题", session_id="same-session", task_id="task-1")
        second = await runtime.chat("第二轮问题", session_id="same-session", task_id="task-2")
        return first, second

    first, second = asyncio.run(scenario())
    assert first.sessionId == second.sessionId == "same-session"
    assert first.taskId == "task-1"
    assert second.taskId == "task-2"

    second_call_messages = completions.messages_by_call[1]
    assert {"role": "user", "content": "第一轮问题"} in second_call_messages
    assert {"role": "assistant", "content": "本轮回答。"} in second_call_messages
    assert second_call_messages[-1] == {"role": "user", "content": "第二轮问题"}


def test_agent_streams_model_content_events():
    class AsyncChunks:
        def __init__(self, chunks):
            self.chunks = chunks

        def __aiter__(self):
            self.index = 0
            return self

        async def __anext__(self):
            if self.index >= len(self.chunks):
                raise StopAsyncIteration
            chunk = self.chunks[self.index]
            self.index += 1
            return chunk

    def chunk(content=None, reasoning=None):
        delta = SimpleNamespace(content=content, reasoning_content=reasoning, tool_calls=[])
        return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])

    class StreamingCompletions:
        async def create(self, **kwargs):
            assert kwargs.get("stream") is True
            return AsyncChunks([
                chunk(reasoning="先检索资料。"),
                chunk(content="第一段"),
                chunk(content="第二段"),
            ])

    events = []
    runtime = AgentRuntime(
        settings=Settings(
            _env_file=None,
            agent_deployment_mode="local",
            agent_expose_reasoning=True,
        ),
        client=SimpleNamespace(chat=SimpleNamespace(completions=StreamingCompletions())),
        registry=ToolRegistry(),
        sessions=SessionStore(20),
        system_prompt="test",
    )

    async def scenario():
        async def emit(event):
            events.append(event)

        return await runtime.chat("test", session_id="session-stream", task_id="task-stream", emit=emit)

    response = asyncio.run(scenario())
    assert response.answer == "第一段第二段"
    assert [item["type"] for item in events] == [
        "turn_started",
        "agent_stream_reasoning",
        "agent_stream_content",
        "agent_stream_content",
        "final",
    ]
    assert events[1]["data"]["reasoning"] == "先检索资料。"
    assert events[2]["data"]["content"] == "第一段"


def test_agent_retries_non_stream_when_stream_is_empty():
    class EmptyAsyncChunks:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    class EmptyThenNonStreamingCompletions:
        def __init__(self):
            self.calls = []

        async def create(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs.get("stream"):
                return EmptyAsyncChunks()
            message = SimpleNamespace(content="非流式回退回答。", tool_calls=[])
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    completions = EmptyThenNonStreamingCompletions()
    events = []
    runtime = AgentRuntime(
        settings=Settings(
            _env_file=None,
            agent_deployment_mode="local",
            agent_stream_empty_fallback_to_non_stream=True,
        ),
        client=SimpleNamespace(chat=SimpleNamespace(completions=completions)),
        registry=ToolRegistry(),
        sessions=SessionStore(20),
        system_prompt="test",
    )

    async def scenario():
        async def emit(event):
            events.append(event)

        return await runtime.chat("test", session_id="session-empty-stream", emit=emit)

    response = asyncio.run(scenario())
    assert response.answer == "非流式回退回答。"
    assert [call.get("stream") for call in completions.calls] == [True, False]
    assert [item["type"] for item in events] == ["turn_started", "final"]


def test_final_sources_respect_material_search_max_top_k():
    class ManySourcesBackend(MaterialBackend):
        async def query(self, *, question, operation, history=None):
            return MaterialToolResult(
                ok=True,
                operation=operation,
                answer="answer",
                references=[
                    {"source": "manual-1.pdf", "relevance": 90},
                    {"source": "manual-2.pdf", "relevance": 80},
                    {"source": "manual-3.pdf", "relevance": 70},
                ],
            )

    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", ManySourcesBackend()))
    runtime = AgentRuntime(
        settings=Settings(
            _env_file=None,
            agent_deployment_mode="local",
            material_search_max_top_k=2,
        ),
        client=SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions())),
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="test",
    )

    response = asyncio.run(runtime.chat("解析 ACQJ40X125-30SB"))
    assert [item.source for item in response.sources] == [
        "manual-1.pdf",
        "manual-2.pdf",
    ]


def test_final_sources_are_returned_for_each_tool_call_in_same_session():
    class SessionSourcesBackend(MaterialBackend):
        async def query(self, *, question, operation, history=None):
            source = "manual-2.pdf" if "SE32" in question else "manual-1.pdf"
            return MaterialToolResult(
                ok=True,
                operation=operation,
                answer=f"{source} answer",
                references=[
                    {"source": source, "page": 8, "relevance": 91},
                ],
            )

    class AlwaysToolThenAnswerCompletions:
        async def create(self, **kwargs):
            if any(item.get("role") == "tool" for item in kwargs["messages"]):
                message = SimpleNamespace(content="基于资料回答。", tool_calls=[])
            else:
                user_message = kwargs["messages"][-1]["content"]
                message = SimpleNamespace(
                    content=None,
                    tool_calls=[
                        SimpleNamespace(
                            id="call-1",
                            function=SimpleNamespace(
                                name="query_material",
                                arguments=json.dumps({"question": user_message}),
                            ),
                            model_dump=lambda exclude_none=True: {
                                "id": "call-1",
                                "type": "function",
                                "function": {
                                    "name": "query_material",
                                    "arguments": json.dumps({"question": user_message}),
                                },
                            },
                        )
                    ],
                )
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", SessionSourcesBackend()))
    runtime = AgentRuntime(
        settings=Settings(
            _env_file=None,
            agent_deployment_mode="local",
            material_search_max_top_k=3,
        ),
        client=SimpleNamespace(
            chat=SimpleNamespace(completions=AlwaysToolThenAnswerCompletions())
        ),
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="test",
    )

    first = asyncio.run(runtime.chat("解析 ACQJ40X125-30SB", session_id="s-1"))
    second = asyncio.run(runtime.chat("解析 SE32Ax160S", session_id="s-1"))

    assert [item.source for item in first.sources] == ["manual-1.pdf"]
    assert [item.source for item in second.sources] == ["manual-2.pdf"]
    assert [item.name for item in second.toolTrace] == ["query_material"]


def test_final_sources_prefer_evidences_over_retrieval_references():
    class RetrievalLikeBackend(MaterialBackend):
        async def query(self, *, question, operation, history=None):
            return MaterialToolResult(
                ok=True,
                operation=operation,
                answer="answer",
                references=[
                    {"source": "manual.pdf", "page": 12, "relevance": 90},
                ],
                raw={
                    "retrieval_mode": True,
                    "sufficient": True,
                    "warnings": [],
                    "evidences": [
                        {
                            "evidence_id": "ev-1",
                            "source": "manual.pdf",
                            "page": 12,
                            "content": "rule",
                            "relevance": 90,
                            "image": "http://rag/static/images/manual_12.jpg",
                            "pdf": "http://rag/static/pdf/manual.pdf",
                        }
                    ],
                },
            )

    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", RetrievalLikeBackend()))
    runtime = AgentRuntime(
        settings=Settings(
            _env_file=None,
            agent_deployment_mode="local",
            material_search_max_top_k=3,
        ),
        client=SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions())),
        registry=registry,
        sessions=SessionStore(20),
        system_prompt="test",
    )

    response = asyncio.run(runtime.chat("解析 ACQJ40X125-30SB"))
    assert len(response.sources) == 1
    assert response.sources[0].evidence_id == "ev-1"
    assert response.sources[0].image == "http://rag/static/images/manual_12.jpg"
    assert response.sources[0].pdf == "http://rag/static/pdf/manual.pdf"
