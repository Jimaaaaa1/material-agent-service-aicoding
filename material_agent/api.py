from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from functools import lru_cache

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse, StreamingResponse

from material_agent.agent import AgentRuntime
from material_agent.config import Settings, get_settings
from material_agent.logging_config import configure_logging
from material_agent.schemas import AgentRequest, AgentResponse


configure_logging(get_settings())
logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def get_runtime() -> AgentRuntime:
    return AgentRuntime.build(get_settings())


async def verify_service_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    settings: Settings = Depends(get_settings),
) -> None:
    if settings.service_api_key and (
        x_api_key is None or not secrets.compare_digest(x_api_key, settings.service_api_key)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key",
        )


@asynccontextmanager
async def lifespan(_: FastAPI):
    configure_logging(get_settings())
    logger.info(
        "Material Agent service starting",
        extra={
            "app_env": get_settings().app_env,
            "agent_model": get_settings().agent_model,
            "agent_deployment_mode": get_settings().agent_deployment_mode,
            "material_backend": get_settings().material_tool_backend,
        },
    )
    runtime = get_runtime()
    try:
        yield
    finally:
        logger.info("Material Agent service stopping")
        await runtime.aclose()
        get_runtime.cache_clear()


app = FastAPI(
    title="Material Agent Service",
    version="0.6.0",
    description="Tool-calling agent facade for the material RAG service",
    lifespan=lifespan,
)


@app.get("/health")
@app.get("/health/live")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/health/ready")
async def readiness(settings: Settings = Depends(get_settings)):
    try:
        settings.validate_runtime()
        get_runtime()
    except Exception as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready", "reason": str(exc)},
        )
    return {
        "status": "ready",
        "agent_model": settings.agent_model,
        "agent_deployment_mode": settings.agent_deployment_mode,
        "material_backend": settings.material_tool_backend,
    }


@app.exception_handler(RuntimeError)
async def runtime_error_handler(_: Request, exc: RuntimeError) -> JSONResponse:
    logger.exception("Agent runtime error", exc_info=True)
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": "Agent 服务暂不可用，请检查运行配置或上游服务。"},
    )


@app.get("/api/v1/agent/tools", dependencies=[Depends(verify_service_key)])
async def list_tools(runtime: AgentRuntime = Depends(get_runtime)) -> dict:
    return {"tools": runtime.tool_registry.definitions()}


@app.get("/api/v1/agent/skills", dependencies=[Depends(verify_service_key)])
async def list_skills(runtime: AgentRuntime = Depends(get_runtime)) -> dict:
    catalog = runtime.skill_registry.catalog() if runtime.skill_registry else []
    return {"skills": catalog}


@app.post(
    "/api/v1/agent/chat",
    response_model=AgentResponse,
    dependencies=[Depends(verify_service_key)],
)
async def chat(
    request: AgentRequest,
    runtime: AgentRuntime = Depends(get_runtime),
) -> AgentResponse:
    session_id = request.sessionId or uuid.uuid4().hex
    task_id = request.taskId or uuid.uuid4().hex
    return await runtime.chat(
        request.message,
        session_id=session_id,
        task_id=task_id,
        history=[item.model_dump() for item in request.history],
    )


def _encode_sse_event(event: dict) -> str:
    """Encode one workbench-style SSE frame.

    The RAG demo service only emits ``data: {...}`` frames and lets the JSON
    ``type`` drive frontend rendering. Keep the richer Agent event fields in
    the JSON payload, but avoid requiring clients to handle SSE ``event:``.
    """

    payload = _to_workbench_event(event)
    return f"data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"


_TOOL_PROGRESS_TEXT: dict[str, str] = {
    "load_skill": "正在加载业务规范",
    "parse_bom_table": "正在解析 BOM",
    "validate_bom_basics": "正在校验 BOM 基础信息",
    "normalize_material_codes_batch": "正在批量规范化 BOM 编码",
    "query_material_batch": "正在批量查询 BOM 物料",
    "review_bom_rules": "正在汇总 BOM 审批结论",
    "normalize_material_code": "正在规范化物料编码",
    "search_material_docs": "正在检索资料",
    "validate_code_result": "正在核对编码结果",
    "validate_code_generation_result": "正在核对生成编码",
    "query_material": "正在查询物料参数",
    "query_code": "正在生成物料编码",
}


def _sanitize_tool_progress(event_type: str, data: dict) -> dict | None:
    if event_type not in {"tool_call", "tool_result"}:
        return None
    tool_name = str(data.get("name") or "")
    base_text = _TOOL_PROGRESS_TEXT.get(tool_name, "正在处理任务")
    if event_type == "tool_call":
        return {
            "type": "progress",
            "stage": "tool",
            "info": base_text,
            "title": base_text,
            "description": base_text,
            "data": {"phase": "started", "message": base_text},
        }

    ok = bool(data.get("ok"))
    done_text = base_text.replace("正在", "", 1)
    message = f"{done_text}完成" if ok else f"{done_text}暂未完成"
    return {
        "type": "progress",
        "stage": "tool",
        "info": message,
        "title": message,
        "description": message,
        "status": 1 if ok else 0,
        "data": {"phase": "completed" if ok else "failed", "message": message},
    }


def _to_workbench_event(event: dict) -> dict:
    event_type = str(event.get("type", "message"))
    data = event.get("data")
    payload_data = dict(data) if isinstance(data, dict) else {}

    for key, value in event.items():
        if key not in {
            "version",
            "eventId",
            "taskId",
            "sessionId",
            "type",
            "title",
            "description",
            "timestamp",
            "data",
        }:
            payload_data.setdefault(key, value)

    sanitized = _sanitize_tool_progress(event_type, payload_data)
    if sanitized is not None:
        payload: dict = {
            "taskId": event.get("taskId"),
            "sessionId": event.get("sessionId"),
            "eventId": event.get("eventId"),
            "eventType": event_type,
            "timestamp": event.get("timestamp"),
            **sanitized,
        }
        if event.get("version") is not None:
            payload["version"] = event["version"]
        return {key: value for key, value in payload.items() if value is not None}

    if event_type == "turn_started":
        frontend_type = "start"
        info = "processing"
    elif event_type == "material_stream_metadata":
        frontend_type = "metadata"
        info = "processing"
    elif event_type == "material_stream_content":
        frontend_type = "content"
        info = "streaming"
    elif event_type == "material_stream_done":
        frontend_type = "material_stream_done"
        info = "completed"
    elif event_type == "agent_stream_content":
        frontend_type = "content"
        info = "streaming"
    elif event_type == "agent_stream_reasoning":
        frontend_type = "reasoning"
        info = "reasoning"
    elif event_type == "final":
        frontend_type = "done"
        info = "completed"
    elif event_type == "error":
        frontend_type = "error"
        info = str(event.get("description") or payload_data.get("error_message") or "error")
    else:
        frontend_type = event_type
        info = str(event.get("description") or "processing")
    if frontend_type in {"start", "model_retry"}:
        stage = "reasoning"
    elif frontend_type in {"skill_loaded", "tool_call", "tool_result", "material_query_completed"}:
        stage = "tool"
    elif frontend_type in {"retrieval_started", "retrieval_completed"}:
        stage = "retrieval"
    elif frontend_type in {
        "bom_parsed",
        "bom_validation_completed",
        "bom_codes_normalized",
        "bom_material_query_started",
        "bom_material_query_completed",
        "bom_review_completed",
    }:
        stage = "bom"
    elif frontend_type in {"validation_completed"}:
        stage = "validation"
    elif frontend_type in {"done"}:
        stage = "final"
    elif frontend_type in {"error"}:
        stage = "error"
    else:
        stage = "progress"

    payload: dict = {
        "type": frontend_type,
        "stage": stage,
        "taskId": event.get("taskId"),
        "sessionId": event.get("sessionId"),
        "eventId": event.get("eventId"),
        "status": 0 if frontend_type == "error" else 1,
        "info": info,
        "title": event.get("title", ""),
        "description": event.get("description", ""),
        "eventType": event_type,
        "timestamp": event.get("timestamp"),
        "data": payload_data,
    }
    if event.get("version") is not None:
        payload["version"] = event["version"]
    if frontend_type == "start":
        payload["createTime"] = event.get("timestamp")
    if frontend_type == "content" and "content" in payload_data:
        payload["content"] = payload_data["content"]
        payload["delta"] = payload_data["content"]
        payload["answerDelta"] = payload_data["content"]
    if frontend_type == "reasoning" and "reasoning" in payload_data:
        payload["reasoning"] = payload_data["reasoning"]
        payload["content"] = payload_data["reasoning"]
    if frontend_type == "retrieval_completed":
        evidences = payload_data.get("evidences")
        if isinstance(evidences, list) and "references" not in payload_data:
            payload_data["references"] = evidences
            payload["references"] = evidences
    if frontend_type == "done":
        sources = payload_data.get("sources")
        if isinstance(sources, list):
            payload_data.setdefault("references", sources)
            payload["sources"] = sources
            payload["references"] = payload_data["references"]
    if frontend_type in {"done", "error"}:
        payload["updateTime"] = event.get("timestamp")
    return {key: value for key, value in payload.items() if value is not None}


@app.post(
    "/api/v1/agent/chat/stream",
    dependencies=[Depends(verify_service_key)],
)
async def chat_stream(
    request: AgentRequest,
    runtime: AgentRuntime = Depends(get_runtime),
) -> StreamingResponse:
    session_id = request.sessionId or uuid.uuid4().hex
    task_id = request.taskId or uuid.uuid4().hex
    logger.info(
        "Agent stream request accepted",
        extra={
            "task_id": task_id,
            "session_id": session_id,
            "message_chars": len(request.message),
            "history_count": len(request.history),
        },
    )

    async def event_generator():
        queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=runtime.settings.agent_event_queue_size)
        last_event_id = 0
        error_emitted = False

        async def emit(event: dict) -> None:
            await queue.put(event)

        agent_task = asyncio.create_task(
            runtime.chat(
                request.message,
                session_id=session_id,
                task_id=task_id,
                history=[item.model_dump() for item in request.history],
                emit=emit,
            ),
            name=f"material-agent-{task_id}",
        )
        try:
            yield "retry: 3000\n\n"
            while not agent_task.done() or not queue.empty():
                try:
                    event = await asyncio.wait_for(
                        queue.get(),
                        timeout=runtime.settings.agent_sse_heartbeat_seconds,
                    )
                except asyncio.TimeoutError:
                    yield f": heartbeat taskId={task_id}\n\n"
                    continue
                last_event_id = max(last_event_id, int(event.get("eventId", 0)))
                error_emitted = error_emitted or event.get("type") == "error"
                yield _encode_sse_event(event)
            await agent_task
            logger.info(
                "Agent stream request completed",
                extra={
                    "task_id": task_id,
                    "session_id": session_id,
                    "last_event_id": last_event_id,
                },
            )
            yield "data: [DONE]\n\n"
        except asyncio.CancelledError:
            logger.info(
                "Agent stream request cancelled",
                extra={"task_id": task_id, "session_id": session_id},
            )
            agent_task.cancel()
            with suppress(asyncio.CancelledError):
                await agent_task
            raise
        except Exception:
            logger.exception("Streaming agent request failed", exc_info=True)
            if not error_emitted:
                error = {
                    "version": "1",
                    "eventId": last_event_id + 1,
                    "taskId": task_id,
                    "sessionId": session_id,
                    "type": "error",
                    "title": "任务执行失败",
                    "description": "Agent 处理失败，请查看服务日志或稍后重试。",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "data": {"errorCode": "stream_failure"},
                    "error_code": "stream_failure",
                }
                yield _encode_sse_event(error)
            yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Pragma": "no-cache",
            "Connection": "keep-alive",
            "Content-Encoding": "identity",
            "X-Content-Type-Options": "nosniff",
            "X-Accel-Buffering": "no",
            "X-Task-ID": task_id,
            "X-Session-ID": session_id,
        },
    )


def _valid_session_id(session_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
        raise HTTPException(status_code=400, detail="Invalid session id")
    return session_id


@app.get("/api/v1/agent/sessions", dependencies=[Depends(verify_service_key)])
async def list_sessions(runtime: AgentRuntime = Depends(get_runtime)) -> dict:
    return {"sessions": await runtime.sessions.list()}


@app.get("/api/v1/agent/sessions/{session_id}", dependencies=[Depends(verify_service_key)])
async def get_session(session_id: str, runtime: AgentRuntime = Depends(get_runtime)) -> dict:
    session_id = _valid_session_id(session_id)
    return {"sessionId": session_id, "messages": await runtime.sessions.get(session_id)}


@app.delete("/api/v1/agent/sessions/{session_id}", dependencies=[Depends(verify_service_key)])
async def delete_session(session_id: str, runtime: AgentRuntime = Depends(get_runtime)) -> dict:
    session_id = _valid_session_id(session_id)
    return {"sessionId": session_id, "deleted": await runtime.sessions.delete(session_id)}


@app.get("/api/v1/agent/diagnostics", dependencies=[Depends(verify_service_key)])
async def diagnostics(
    settings: Settings = Depends(get_settings),
    runtime: AgentRuntime = Depends(get_runtime),
) -> dict:
    return {
        "version": app.version,
        "agent": {
            "model": settings.agent_model,
            "deployment_mode": settings.agent_deployment_mode,
            "base_url_configured": bool(settings.agent_base_url),
            "api_key_configured": bool(settings.agent_api_key),
            "fallback_configured": bool(
                settings.agent_fallback_model
                and (
                    settings.agent_fallback_api_key
                    or settings.agent_fallback_deployment_mode == "local"
                )
            ),
            "fallback_deployment_mode": settings.agent_fallback_deployment_mode,
            "max_tool_rounds": settings.agent_max_tool_rounds,
            "max_tool_calls_per_task": settings.agent_max_tool_calls_per_task,
            "tool_result_max_chars": settings.agent_tool_result_max_chars,
        },
        "material": {
            "backend": settings.material_tool_backend,
            "api_mode": settings.material_api_mode,
            "search_endpoint": settings.material_search_endpoint,
            "api_key_configured": bool(settings.material_api_key),
        },
        "tools": runtime.tool_registry.names(),
        "skills": runtime.skill_registry.names() if runtime.skill_registry else [],
        "session_storage": "file",
        "service_auth_enabled": bool(settings.service_api_key),
    }
