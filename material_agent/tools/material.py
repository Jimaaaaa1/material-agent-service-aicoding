from __future__ import annotations

import json
import inspect
import logging
import sys
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

import httpx

from material_agent.config import Settings
from material_agent.schemas import MaterialReference, MaterialToolResult, RetrievalEvidence
from material_agent.tools.base import Tool, ToolContext
from material_agent.tools.evidence import (
    EvidenceStore,
    RetrievalBackend,
    build_retrieval_backend,
    fallback_code_query,
    should_use_retry_result,
)


Operation = Literal["query_material", "query_code"]
StreamEventPublisher = Callable[[dict[str, Any]], Awaitable[None]]
logger = logging.getLogger(__name__)


class MaterialBackend(ABC):
    @abstractmethod
    async def query(
        self,
        *,
        question: str,
        operation: Operation,
        history: list[dict[str, str]] | None = None,
        publish_stream_event: StreamEventPublisher | None = None,
    ) -> MaterialToolResult:
        raise NotImplementedError

    async def aclose(self) -> None:
        return None


def _visit_api(operation: Operation) -> str:
    return "queryMaterial" if operation == "query_material" else "queryCode"


def _supports_stream_event_publisher(backend: MaterialBackend) -> bool:
    parameters = inspect.signature(backend.query).parameters
    return (
        "publish_stream_event" in parameters
        or any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())
    )


def _backend_reference_limit(backend: MaterialBackend) -> int:
    settings = getattr(backend, "settings", None)
    value = getattr(settings, "material_search_max_top_k", 5)
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 5


def _reference_from_evidence(evidence: RetrievalEvidence) -> MaterialReference:
    return MaterialReference(
        source=evidence.source,
        page=evidence.page,
        relevance=evidence.relevance,
        image=evidence.image or "",
        pdf=evidence.pdf or "",
    )


def _format_evidence_answer(
    *,
    operation: Operation,
    query: str,
    evidences: list[RetrievalEvidence],
    sufficient: bool,
    warnings: list[str],
) -> str:
    if not evidences:
        return (
            "外部资料检索未返回可用证据。请不要编造物料参数；"
            "需要让用户补充更完整的型号、系列或技术参数。"
        )
    label = "物料编码解析" if operation == "query_material" else "物料编码查询/生成"
    lines = [
        f"{label}已完成外部资料检索，问题：{query}",
        (
            "证据充分性：可用于生成初步结论。"
            if sufficient
            else "证据充分性：不足，最终结论需要人工复核。"
        ),
        "请只基于以下证据组织最终回答，并保留不确定项；最终回答必须遵循已加载 Skill 的统一输出模板：",
    ]
    for index, evidence in enumerate(evidences, start=1):
        page = f"，页码 {evidence.page}" if evidence.page is not None else ""
        meta = (
            f"证据 {index}：{evidence.source}{page}，"
            f"相关性 {evidence.relevance}%，evidenceId={evidence.evidence_id}"
        )
        lines.append(meta)
        if evidence.content.strip():
            lines.append(evidence.content.strip())
    if warnings:
        lines.append("检索警告：" + "；".join(warnings))
    return "\n".join(lines)


def _public_media_url(value: Any) -> str | None:
    text = str(value or "").strip()
    if text.startswith(("http://", "https://", "/")):
        return text
    return None


def _parse_static_response(payload: dict[str, Any], operation: Operation) -> MaterialToolResult:
    if payload.get("status") != 1:
        return MaterialToolResult(
            ok=False,
            operation=operation,
            error_code="material_api_error",
            error_message=str(payload.get("info") or "物料服务返回失败状态"),
            raw=payload,
        )
    data = payload.get("data") or []
    item = data[0] if data else {}
    refs = [MaterialReference.model_validate(ref) for ref in item.get("referenceList", [])]
    return MaterialToolResult(
        ok=True,
        operation=operation,
        answer=str(item.get("answer", "")),
        references=refs,
    )


def _parse_sse_response(text: str, operation: Operation) -> MaterialToolResult:
    answer = ""
    references: list[MaterialReference] = []
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        value = line[5:].strip()
        if not value or value == "[DONE]":
            continue
        event = json.loads(value)
        event_type = event.get("type")
        if event_type == "metadata":
            references = [
                MaterialReference.model_validate(ref)
                for ref in event.get("data", {}).get("referenceList", [])
            ]
        elif event_type == "content":
            answer += str(event.get("content", ""))
        elif event_type == "done":
            answer = str(event.get("data", {}).get("answer", answer))
        elif event_type == "error":
            return MaterialToolResult(
                ok=False,
                operation=operation,
                error_code="material_api_error",
                error_message=str(event.get("info", "物料流式服务异常")),
            )
    return MaterialToolResult(
        ok=bool(answer or references),
        operation=operation,
        answer=answer,
        references=references,
        error_code=None if (answer or references) else "empty_response",
        error_message=None if (answer or references) else "物料服务返回了空结果",
    )


def _apply_sse_event(
    event: dict[str, Any],
    *,
    operation: Operation,
    state: dict[str, Any],
) -> MaterialToolResult | None:
    event_type = event.get("type")
    if event_type == "metadata":
        state["references"] = [
            MaterialReference.model_validate(ref)
            for ref in event.get("data", {}).get("referenceList", [])
        ]
    elif event_type == "content":
        state["answer"] = str(state.get("answer", "")) + str(event.get("content", ""))
    elif event_type == "done":
        state["answer"] = str(event.get("data", {}).get("answer", state.get("answer", "")))
    elif event_type == "error":
        return MaterialToolResult(
            ok=False,
            operation=operation,
            error_code="material_api_error",
            error_message=str(event.get("info", "物料流式服务异常")),
        )
    return None


class HttpMaterialBackend(MaterialBackend):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        timeout = httpx.Timeout(
            timeout=settings.material_api_timeout,
            connect=settings.material_api_connect_timeout,
        )
        transport = httpx.AsyncHTTPTransport(retries=settings.material_api_retries)
        self.client = httpx.AsyncClient(timeout=timeout, transport=transport)
        self._closed = False

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            await self.client.aclose()

    async def query(
        self,
        *,
        question: str,
        operation: Operation,
        history: list[dict[str, str]] | None = None,
        publish_stream_event: StreamEventPublisher | None = None,
    ) -> MaterialToolResult:
        headers = {
            "Accept": (
                "text/event-stream"
                if self.settings.material_api_mode == "stream"
                else "application/json"
            )
        }
        if self.settings.material_api_key:
            headers["X-API-Key"] = self.settings.material_api_key
        body = {
            "question": question,
            "visitApi": _visit_api(operation),
            "history": history or [],
        }
        try:
            if self.settings.material_api_mode == "stream":
                return await self._query_stream(
                    headers=headers,
                    body=body,
                    operation=operation,
                    publish_stream_event=publish_stream_event,
                )
            response = await self.client.post(
                self.settings.material_endpoint,
                headers=headers,
                json=body,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            return MaterialToolResult(
                ok=False,
                operation=operation,
                error_code="material_http_status",
                error_message=f"物料 API 返回 HTTP {exc.response.status_code}",
            )
        except httpx.HTTPError as exc:
            return MaterialToolResult(
                ok=False,
                operation=operation,
                error_code="material_unavailable",
                error_message=f"无法访问物料 API：{exc}",
            )

        try:
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("物料 API JSON 顶层必须是对象")
            return _parse_static_response(payload, operation)
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            return MaterialToolResult(
                ok=False,
                operation=operation,
                error_code="material_invalid_response",
                error_message=f"物料 API 返回格式无效：{exc}",
            )

    async def _query_stream(
        self,
        *,
        headers: dict[str, str],
        body: dict[str, Any],
        operation: Operation,
        publish_stream_event: StreamEventPublisher | None,
    ) -> MaterialToolResult:
        state: dict[str, Any] = {"answer": "", "references": []}
        try:
            async with self.client.stream(
                "POST",
                self.settings.material_endpoint,
                headers=headers,
                json=body,
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    value = line[5:].strip()
                    if not value or value == "[DONE]":
                        continue
                    event = json.loads(value)
                    if publish_stream_event is not None:
                        await publish_stream_event(event)
                    failure = _apply_sse_event(event, operation=operation, state=state)
                    if failure is not None:
                        return failure
        except httpx.HTTPStatusError as exc:
            return MaterialToolResult(
                ok=False,
                operation=operation,
                error_code="material_http_status",
                error_message=f"物料 API 返回 HTTP {exc.response.status_code}",
            )
        except httpx.HTTPError as exc:
            return MaterialToolResult(
                ok=False,
                operation=operation,
                error_code="material_unavailable",
                error_message=f"无法访问物料 API：{exc}",
            )
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return MaterialToolResult(
                ok=False,
                operation=operation,
                error_code="material_invalid_response",
                error_message=f"物料流式 API 返回格式无效：{exc}",
            )

        answer = str(state.get("answer", ""))
        references = list(state.get("references", []))
        return MaterialToolResult(
            ok=bool(answer or references),
            operation=operation,
            answer=answer,
            references=references,
            error_code=None if (answer or references) else "empty_response",
            error_message=None if (answer or references) else "物料服务返回了空结果",
        )


class LocalMaterialBackend(MaterialBackend):
    """Lazy adapter for the existing material project; model loading happens on first use."""

    def __init__(self, project_path: Path) -> None:
        self.project_path = project_path.resolve()
        self._service: Any = None

    def _load_service(self) -> Any:
        if self._service is not None:
            return self._service
        if not self.project_path.exists():
            raise RuntimeError(f"本地物料项目不存在：{self.project_path}")
        project = str(self.project_path)
        if project not in sys.path:
            sys.path.insert(0, project)
        from app.rag_service import rag_service

        self._service = rag_service
        return self._service

    async def query(
        self,
        *,
        question: str,
        operation: Operation,
        history: list[dict[str, str]] | None = None,
        publish_stream_event: StreamEventPublisher | None = None,
    ) -> MaterialToolResult:
        del publish_stream_event
        service = self._load_service()
        try:
            answer, docs = await service.generate_response(
                question,
                _visit_api(operation),
                history=history or [],
            )
        except Exception as exc:
            return MaterialToolResult(
                ok=False,
                operation=operation,
                error_code="local_rag_error",
                error_message=f"本地物料 RAG 调用失败：{exc}",
            )

        references = []
        for doc in docs:
            metadata = getattr(doc, "metadata", {}) or {}
            relevance = str(metadata.get("relevance_score", "0")).rstrip("%")
            try:
                score = max(0, min(100, int(float(relevance))))
            except ValueError:
                score = 0
            references.append(
                MaterialReference(
                    source=str(metadata.get("source", "unknown")),
                    relevance=score,
                    page=metadata.get("page") or metadata.get("page_number"),
                )
            )
        return MaterialToolResult(
            ok=True,
            operation=operation,
            answer=str(answer).split("</think>")[-1].strip(),
            references=references,
        )


class RetrievalMaterialBackend(MaterialBackend):
    """Material query adapter that delegates retrieval only and lets the Agent synthesize."""

    def __init__(self, settings: Settings, retrieval_backend: RetrievalBackend) -> None:
        self.settings = settings
        self.retrieval_backend = retrieval_backend

    async def query(
        self,
        *,
        question: str,
        operation: Operation,
        history: list[dict[str, str]] | None = None,
        publish_stream_event: StreamEventPublisher | None = None,
    ) -> MaterialToolResult:
        del history, publish_stream_event
        top_k = _backend_reference_limit(self)
        result = await self.retrieval_backend.search(
            query=question,
            top_k=top_k,
        )
        if operation == "query_material":
            retry_query = fallback_code_query(question, result)
            if retry_query is not None:
                logger.info(
                    "Material retrieval retry with code-only query",
                    extra={
                        "operation": operation,
                        "original_query": question,
                        "retry_query": retry_query,
                        "first_ok": result.ok,
                        "first_evidence_count": len(result.evidences),
                        "first_sufficient": result.sufficient,
                    },
                )
                retry_result = await self.retrieval_backend.search(
                    query=retry_query,
                    top_k=top_k,
                )
                if should_use_retry_result(result, retry_result):
                    retry_result.warnings.append("首轮检索证据不足，已使用纯编码补充检索")
                    result = retry_result
        if not result.ok:
            return MaterialToolResult(
                ok=False,
                operation=operation,
                error_code=result.error_code or "retrieval_material_error",
                error_message=result.error_message or "物料资料检索失败",
            )
        evidences = result.evidences[:top_k]
        evidence_payload = [item.model_dump(exclude_none=True) for item in evidences]
        return MaterialToolResult(
            ok=bool(evidences),
            operation=operation,
            answer=_format_evidence_answer(
                operation=operation,
                query=result.query,
                evidences=evidences,
                sufficient=result.sufficient,
                warnings=result.warnings,
            ),
            references=[_reference_from_evidence(item) for item in evidences],
            error_code=None if evidences else "empty_retrieval",
            error_message=None if evidences else "物料资料检索未返回结果",
            raw={
                "retrieval_mode": True,
                "sufficient": result.sufficient,
                "warnings": result.warnings,
                "evidences": evidence_payload,
            },
        )

    async def aclose(self) -> None:
        await self.retrieval_backend.aclose()


class MaterialQueryTool(Tool):
    def __init__(
        self,
        operation: Operation,
        backend: MaterialBackend,
        evidence_store: EvidenceStore | None = None,
    ) -> None:
        self.operation = operation
        self.backend = backend
        self.evidence_store = evidence_store
        self.name = operation
        self.description = (
            "解析物料编码、查询产品参数，并返回资料引用。仅在用户提供了编码或询问现有物料参数时调用。"
            if operation == "query_material"
            else "根据用户提供的产品系列和技术参数查询或生成标准物料编码；缺少关键参数时应先向用户追问。"
        )
        self.parameters = {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "完整、独立的物料问题，必须保留型号和技术参数",
                    "minLength": 1,
                },
            },
            "required": ["question"],
            "additionalProperties": False,
        }

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return {
            "material-query"
            if self.operation == "query_material"
            else "material-code-generation"
        }

    async def execute(
        self,
        question: str,
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        reference_limit = _backend_reference_limit(self.backend)

        async def publish_stream_event(event: dict[str, Any]) -> None:
            if context is None:
                return
            event_type = str(event.get("type") or "message")
            if event_type == "metadata":
                references = event.get("data", {}).get("referenceList", [])
                if not isinstance(references, list):
                    references = []
                references = references[:reference_limit]
                await context.publish(
                    "material_stream_metadata",
                    title="物料资料已返回",
                    description=f"外部物料服务已返回 {len(references)} 条资料引用。",
                    data={"operation": self.operation, "referenceList": references},
                )
            elif event_type == "content":
                content = str(event.get("content", ""))
                if content:
                    await context.publish(
                        "material_stream_content",
                        title="物料答案生成中",
                        description="外部物料服务正在流式返回答案。",
                        data={"operation": self.operation, "content": content},
                    )
            elif event_type == "done":
                await context.publish(
                    "material_stream_done",
                    title="物料流式返回完成",
                    description="外部物料服务已完成流式返回。",
                    data={"operation": self.operation},
                )

        if context is not None and _supports_stream_event_publisher(self.backend):
            result = await self.backend.query(
                question=question,
                operation=self.operation,
                publish_stream_event=publish_stream_event,
            )
        else:
            result = await self.backend.query(question=question, operation=self.operation)
        payload = result.model_dump(exclude_none=True)
        raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
        if raw.get("retrieval_mode"):
            evidences = raw.get("evidences") if isinstance(raw.get("evidences"), list) else []
            payload["evidences"] = evidences[:reference_limit]
            warnings = raw.get("warnings") if isinstance(raw.get("warnings"), list) else []
            payload["warnings"] = [str(item) for item in warnings if str(item).strip()]
            payload["sufficient"] = bool(raw.get("sufficient"))
            if context is not None and self.evidence_store is not None:
                evidence_ids = [
                    str(item.get("evidence_id") or "").strip()
                    for item in payload["evidences"]
                    if isinstance(item, dict) and str(item.get("evidence_id") or "").strip()
                ]
                if evidence_ids:
                    await self.evidence_store.record(context.session_id, evidence_ids)
        # 页面图片可能是巨大的 Base64。模型只需要知道图片是否存在，实际图片仍由原物料 API 提供。
        for reference in payload.get("references", []):
            image = reference.pop("image", "")
            reference["image_available"] = bool(image)
        payload["references"] = list(payload.get("references", []))[:reference_limit]
        payload.pop("raw", None)
        if context is not None:
            if payload.get("evidences"):
                references = [
                    {
                        "source": item.get("source", "unknown"),
                        "page": item.get("page"),
                        "relevance": item.get("relevance", 0),
                        "image": _public_media_url(item.get("image")),
                        "pdf": _public_media_url(item.get("pdf")),
                        "imageAvailable": bool(item.get("image")),
                    }
                    for item in payload.get("evidences", [])[:reference_limit]
                    if isinstance(item, dict)
                ]
            else:
                references = [
                    {
                        "source": item.get("source", "unknown"),
                        "page": item.get("page"),
                        "relevance": item.get("relevance", 0),
                        "imageAvailable": item.get("image_available", False),
                    }
                    for item in payload.get("references", [])[:reference_limit]
                ]
            label = "物料编码解析" if self.operation == "query_material" else "物料编码生成"
            await context.publish(
                "material_query_completed",
                title=f"{label}完成" if result.ok else f"{label}失败",
                description=(
                    f"{label}已返回结果，并获得 {len(payload.get('references', []))} 条资料引用。"
                    if result.ok
                    else f"{label}服务调用失败，请根据错误代码检查后端。"
                ),
                data={
                    "ok": result.ok,
                    "operation": self.operation,
                    "answerPreview": result.answer[:500],
                    "referenceCount": len(payload.get("references", [])),
                    "references": references,
                    "errorCode": result.error_code,
                },
            )
        return payload

    async def aclose(self) -> None:
        await self.backend.aclose()


def build_material_backend(settings: Settings) -> MaterialBackend:
    if settings.material_api_mode == "retrieval":
        return RetrievalMaterialBackend(settings, build_retrieval_backend(settings))
    if settings.material_tool_backend == "local":
        return LocalMaterialBackend(settings.material_local_project_path)
    return HttpMaterialBackend(settings)
