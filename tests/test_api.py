import asyncio

import pytest
from fastapi import HTTPException

from material_agent.api import _encode_sse_event, chat_stream, verify_service_key
from material_agent.config import Settings
from material_agent.schemas import AgentRequest, AgentResponse


def test_service_key_rejects_invalid_value():
    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        service_api_key="correct-key",
    )
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(verify_service_key("wrong-key", settings))
    assert exc_info.value.status_code == 401


def test_service_key_accepts_valid_value():
    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        service_api_key="correct-key",
    )
    asyncio.run(verify_service_key("correct-key", settings))


def test_sse_event_uses_workbench_data_json_fields():
    frame = _encode_sse_event(
        {
            "version": "1",
            "eventId": 3,
            "type": "retrieval_completed",
            "taskId": "task-1",
            "sessionId": "session-1",
            "title": "知识库检索完成",
            "description": "找到两条资料。",
            "timestamp": "2026-07-15T00:00:00+00:00",
            "data": {"evidenceCount": 2},
        }
    )
    assert frame.startswith("data: ")
    assert "\nevent: " not in frame
    assert "\nid: " not in frame
    assert '"type":"retrieval_completed"' in frame
    assert '"stage":"retrieval"' in frame
    assert '"status":1' in frame
    assert '"info":"找到两条资料。"' in frame
    assert '"title":"知识库检索完成"' in frame
    assert '"evidenceCount":2' in frame
    assert frame.endswith("\n\n")


def test_sse_final_event_exposes_sources_and_references():
    frame = _encode_sse_event(
        {
            "version": "1",
            "eventId": 5,
            "type": "final",
            "taskId": "task-1",
            "sessionId": "session-1",
            "title": "任务完成",
            "description": "完成。",
            "timestamp": "2026-07-15T00:00:00+00:00",
            "data": {
                "answer": "基于资料回答。",
                "sources": [{"source": "manual.pdf", "page": 12, "relevance": 90}],
            },
        }
    )
    assert '"type":"done"' in frame
    assert '"sources":[{"source":"manual.pdf","page":12,"relevance":90}]' in frame
    assert '"references":[{"source":"manual.pdf","page":12,"relevance":90}]' in frame


def test_sse_retrieval_event_exposes_references_alias():
    frame = _encode_sse_event(
        {
            "version": "1",
            "eventId": 3,
            "type": "retrieval_completed",
            "taskId": "task-1",
            "sessionId": "session-1",
            "title": "知识库检索完成",
            "description": "找到一条资料。",
            "timestamp": "2026-07-15T00:00:00+00:00",
            "data": {
                "evidences": [
                    {"evidenceId": "ev-1", "source": "manual.pdf", "page": 12}
                ]
            },
        }
    )
    assert '"type":"retrieval_completed"' in frame
    assert '"references":[{"evidenceId":"ev-1","source":"manual.pdf","page":12}]' in frame


def test_sse_event_maps_streaming_content_and_reasoning_fields():
    content_frame = _encode_sse_event(
        {
            "version": "1",
            "eventId": 1,
            "type": "agent_stream_content",
            "taskId": "task-1",
            "sessionId": "session-1",
            "timestamp": "2026-07-15T00:00:00+00:00",
            "data": {"content": "hello"},
        }
    )
    reasoning_frame = _encode_sse_event(
        {
            "version": "1",
            "eventId": 2,
            "type": "agent_stream_reasoning",
            "taskId": "task-1",
            "sessionId": "session-1",
            "timestamp": "2026-07-15T00:00:00+00:00",
            "data": {"reasoning": "thinking"},
        }
    )
    assert '"type":"content"' in content_frame
    assert '"content":"hello"' in content_frame
    assert '"delta":"hello"' in content_frame
    assert '"answerDelta":"hello"' in content_frame
    assert '"type":"reasoning"' in reasoning_frame
    assert '"reasoning":"thinking"' in reasoning_frame
    assert '"content":"thinking"' in reasoning_frame


def test_sse_tool_events_are_sanitized_for_frontend():
    call_frame = _encode_sse_event(
        {
            "version": "1",
            "eventId": 1,
            "type": "tool_call",
            "taskId": "task-1",
            "sessionId": "session-1",
            "timestamp": "2026-07-15T00:00:00+00:00",
            "data": {
                "name": "search_material_docs",
                "arguments": {"query": "ACQJ25X50-20S"},
            },
        }
    )
    result_frame = _encode_sse_event(
        {
            "version": "1",
            "eventId": 2,
            "type": "tool_result",
            "taskId": "task-1",
            "sessionId": "session-1",
            "timestamp": "2026-07-15T00:00:00+00:00",
            "data": {
                "name": "search_material_docs",
                "ok": False,
                "error_code": "retrieval_http_status",
            },
        }
    )
    assert '"type":"progress"' in call_frame
    assert "正在检索资料" in call_frame
    assert "search_material_docs" not in call_frame
    assert "ACQJ25X50-20S" not in call_frame
    assert "arguments" not in call_frame
    assert "retrieval_http_status" not in result_frame


def test_stream_endpoint_exposes_task_headers_and_workbench_event():
    class FakeRuntime:
        settings = Settings(
            _env_file=None,
            agent_deployment_mode="local",
            agent_event_queue_size=10,
            agent_sse_heartbeat_seconds=1,
        )

        async def chat(self, message, *, session_id, task_id, history, emit):
            await emit(
                {
                    "version": "1",
                    "eventId": 1,
                    "taskId": task_id,
                    "sessionId": session_id,
                    "type": "turn_started",
                    "title": "任务开始",
                    "description": "正在处理。",
                    "timestamp": "2026-07-15T00:00:00+00:00",
                    "data": {},
                }
            )
            return AgentResponse(
                sessionId=session_id,
                taskId=task_id,
                answer="完成",
                toolTrace=[],
            )

    async def scenario():
        response = await chat_stream(
            AgentRequest(message="test", sessionId="session-1", taskId="task-1"),
            FakeRuntime(),
        )
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
        return response, "".join(chunks)

    response, body = asyncio.run(scenario())
    assert response.headers["x-task-id"] == "task-1"
    assert response.headers["x-session-id"] == "session-1"
    assert response.headers["cache-control"] == "no-cache, no-transform"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["content-encoding"] == "identity"
    assert '"type":"start"' in body
    assert '"stage":"reasoning"' in body
    assert '"eventType":"turn_started"' in body
    assert '"status":1' in body
    assert '"title":"任务开始"' in body
    assert body.endswith("data: [DONE]\n\n")


def test_stream_endpoint_accepts_numeric_task_id_from_frontend():
    class FakeRuntime:
        settings = Settings(
            _env_file=None,
            agent_deployment_mode="local",
            agent_event_queue_size=10,
            agent_sse_heartbeat_seconds=1,
        )

        async def chat(self, message, *, session_id, task_id, history, emit):
            await emit(
                {
                    "version": "1",
                    "eventId": 1,
                    "taskId": task_id,
                    "sessionId": session_id,
                    "type": "turn_started",
                    "title": "任务开始",
                    "description": "正在处理。",
                    "timestamp": "2026-07-15T00:00:00+00:00",
                    "data": {},
                }
            )
            return AgentResponse(
                sessionId=session_id,
                taskId=task_id,
                answer="完成",
                toolTrace=[],
            )

    async def scenario():
        request = AgentRequest(
            sessionId="rVLvd1-00i",
            message="ACQJ25X50-20S",
            taskId=1785130211,
        )
        response = await chat_stream(request, FakeRuntime())
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
        return response, "".join(chunks)

    response, body = asyncio.run(scenario())
    assert response.headers["x-task-id"] == "1785130211"
    assert response.headers["x-session-id"] == "rVLvd1-00i"
    assert '"taskId":"1785130211"' in body
