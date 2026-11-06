from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from openai import AsyncOpenAI

from material_agent.config import Settings
from material_agent.intent import (
    IntentDecision,
    classify_intent,
    parse_model_intent,
    should_use_model_router,
)
from material_agent.prompts import MATERIAL_SYSTEM_PROMPT
from material_agent.schemas import AgentResponse, ToolTrace
from material_agent.sessions import SessionStore
from material_agent.skills import SkillRegistry
from material_agent.tools import (
    EvidenceStore,
    LoadSkillTool,
    MaterialQueryTool,
    NormalizeMaterialCodesBatchTool,
    NormalizeMaterialCodeTool,
    ParseBomTableTool,
    QueryErpInventoryBatchTool,
    QueryErpInventoryTool,
    QueryMaterialBatchTool,
    ReviewBomRulesTool,
    SearchMaterialDocsTool,
    ToolContext,
    ToolRegistry,
    ValidateBomBasicsTool,
    ValidateCodeGenerationResultTool,
    ValidateCodeResultTool,
    build_erp_inventory_backend,
    build_material_backend,
    build_retrieval_backend,
)


EventEmitter = Callable[[dict[str, Any]], Awaitable[None]]
logger = logging.getLogger(__name__)


EVENT_META = {
    "turn_started": ("任务开始", "已接收请求，正在分析任务并选择处理步骤。"),
    "agent_stream_content": ("答案生成中", "Agent 正在流式生成最终回答。"),
    "agent_stream_reasoning": ("思考中", "Agent 正在流式返回模型思考过程。"),
    "model_retry": ("模型响应重试", "模型未返回有效内容，正在重新请求。"),
    "error": ("任务执行失败", "任务执行过程中发生错误，请检查错误代码。"),
    "final": ("任务完成", "Agent 已完成当前任务并生成最终结果。"),
}

TOOL_LABELS = {
    "parse_bom_table": "BOM 解析",
    "validate_bom_basics": "BOM 基础校验",
    "normalize_material_codes_batch": "BOM 编码批量规范化",
    "query_material_batch": "BOM 物料批量查询",
    "query_erp_inventory_batch": "BOM ERP 库存批量查询",
    "review_bom_rules": "BOM 审批汇总",
    "normalize_material_code": "编码规范化",
    "search_material_docs": "知识库检索",
    "validate_code_result": "纠错结果校验",
    "validate_code_generation_result": "编码生成结果校验",
    "query_material": "物料编码解析",
    "query_code": "物料编码生成",
    "query_erp_inventory": "ERP 库存查询",
    "load_skill": "业务规范加载",
}


def _required_current_turn_tools(
    intent: IntentDecision,
    available_tools: set[str],
) -> list[str]:
    """Tools that must run before accepting a factual material answer."""

    if intent.name == "general" or intent.missing_fields:
        return []
    return [
        name
        for name in intent.required_tools
        if name in available_tools and name != "load_skill"
    ]


def _missing_required_current_turn_tools(
    required_tools: list[str],
    trace: list[ToolTrace],
) -> list[str]:
    executed = {item.name for item in trace}
    return [name for name in required_tools if name not in executed]


def _preview_text(value: Any, limit: int = 160) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    return text if len(text) <= limit else f"{text[:limit]}..."


def _argument_summary(arguments: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for key, value in arguments.items():
        if isinstance(value, str):
            summary[key] = _preview_text(value, 200)
        elif isinstance(value, (int, float, bool)) or value is None:
            summary[key] = value
        elif isinstance(value, list):
            summary[key] = {"type": "list", "length": len(value)}
        elif isinstance(value, dict):
            summary[key] = {"type": "object", "keys": sorted(value.keys())[:20]}
        else:
            summary[key] = type(value).__name__
    return summary


def _safe_relevance(value: Any) -> int:
    try:
        return max(0, min(100, int(float(str(value or 0).rstrip("%")))))
    except (TypeError, ValueError):
        return 0


def _dedupe_sources(sources: list[dict[str, Any]], *, limit: int) -> list[dict[str, Any]]:
    seen: set[tuple[str, int | None, str | None]] = set()
    result: list[dict[str, Any]] = []
    limit = max(1, int(limit))
    for item in sources:
        source = str(item.get("source") or "unknown")
        page = item.get("page")
        evidence_id = item.get("evidence_id")
        key = (source, page if isinstance(page, int) or page is None else None, evidence_id)
        if key in seen:
            continue
        seen.add(key)
        result.append(
            {
                "source": source,
                "page": page if isinstance(page, int) or page is None else None,
                "relevance": _safe_relevance(item.get("relevance")),
                "evidence_id": evidence_id,
                "document_type": item.get("document_type"),
                "image": item.get("image"),
                "pdf": item.get("pdf"),
            }
        )
        if len(result) >= limit:
            break
    return result


def _collect_tool_artifacts(
    result: dict[str, Any],
    *,
    sources: list[dict[str, Any]],
    warnings: list[str],
) -> str | None:
    for warning in result.get("warnings") or []:
        text = str(warning).strip()
        if text and text not in warnings:
            warnings.append(text)
    evidences = result.get("evidences") or result.get("evidenceList") or []
    for evidence in evidences:
        if isinstance(evidence, dict):
            sources.append(
                {
                    "source": evidence.get("source"),
                    "page": evidence.get("page"),
                    "relevance": evidence.get("relevance", 0),
                    "evidence_id": evidence.get("evidence_id") or evidence.get("evidenceId"),
                    "document_type": evidence.get("document_type")
                    or evidence.get("documentType"),
                    "image": evidence.get("image"),
                    "pdf": evidence.get("pdf"),
                }
            )
    if not evidences:
        for reference in result.get("references") or result.get("referenceList") or []:
            if isinstance(reference, dict):
                sources.append(
                    {
                        "source": reference.get("source"),
                        "page": reference.get("page"),
                        "relevance": reference.get("relevance", 0),
                        "evidence_id": reference.get("evidence_id")
                        or reference.get("evidenceId"),
                        "document_type": reference.get("document_type")
                        or reference.get("documentType"),
                        "image": reference.get("image"),
                        "pdf": reference.get("pdf"),
                    }
                )
    if result.get("error_code"):
        message = str(result.get("error_message") or result.get("error_code"))
        if message and message not in warnings:
            warnings.append(message)
        return "error"
    if result.get("safe_to_use") is False or result.get("status") == "needs_review":
        return "needs_review"
    return None


def _loads_json_object(text: str) -> dict[str, Any]:
    value = str(text or "").strip()
    if value.startswith("```"):
        value = value.strip("`").strip()
        if value.lower().startswith("json"):
            value = value[4:].strip()
    try:
        payload = json.loads(value)
    except json.JSONDecodeError:
        start = value.find("{")
        end = value.rfind("}")
        if start < 0 or end <= start:
            raise
        payload = json.loads(value[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("intent router response must be a JSON object")
    return payload


@dataclass(init=False)
class AgentRuntime:
    settings: Settings
    client: Any
    tool_registry: ToolRegistry
    sessions: SessionStore
    system_prompt: str
    skill_registry: SkillRegistry | None = None
    fallback_client: Any | None = None
    fallback_model: str = ""
    concurrency_limiter: asyncio.Semaphore | None = None

    def __init__(
        self,
        *,
        settings: Settings,
        client: Any,
        sessions: SessionStore,
        system_prompt: str,
        tool_registry: ToolRegistry | None = None,
        registry: ToolRegistry | None = None,
        skill_registry: SkillRegistry | None = None,
        fallback_client: Any | None = None,
        fallback_model: str = "",
        concurrency_limiter: asyncio.Semaphore | None = None,
    ) -> None:
        resolved_tool_registry = tool_registry or registry
        if resolved_tool_registry is None:
            raise TypeError("AgentRuntime requires tool_registry")
        self.settings = settings
        self.client = client
        self.tool_registry = resolved_tool_registry
        self.sessions = sessions
        self.system_prompt = system_prompt
        self.skill_registry = skill_registry
        self.fallback_client = fallback_client
        self.fallback_model = fallback_model
        self.concurrency_limiter = concurrency_limiter

    @property
    def registry(self) -> ToolRegistry:
        """Backward-compatible alias for the tool registry."""

        return self.tool_registry

    @classmethod
    def build_tool_registry(
        cls,
        settings: Settings,
        skill_registry: SkillRegistry | None = None,
    ) -> ToolRegistry:
        if skill_registry is None:
            skill_root = Path(__file__).resolve().parent / "resources" / "skills"
            skill_registry = SkillRegistry(
                skill_root,
                max_body_chars=settings.agent_skill_max_chars,
            )
        retrieval_backend = build_retrieval_backend(settings)
        material_backend = build_material_backend(settings, retrieval_backend)
        erp_inventory_backend = build_erp_inventory_backend(settings)
        evidence_store = EvidenceStore()
        tool_registry = ToolRegistry(enforce_skill_loading=True)
        tool_registry.register(
            LoadSkillTool(skill_registry, settings.agent_max_skills_per_task)
        )
        tool_registry.register(ParseBomTableTool())
        tool_registry.register(ValidateBomBasicsTool())
        tool_registry.register(NormalizeMaterialCodesBatchTool())
        tool_registry.register(QueryMaterialBatchTool(material_backend))
        tool_registry.register(
            QueryErpInventoryBatchTool(
                erp_inventory_backend,
                default_limit=settings.erp_inventory_default_limit,
            )
        )
        tool_registry.register(ReviewBomRulesTool())
        tool_registry.register(NormalizeMaterialCodeTool())
        tool_registry.register(
            SearchMaterialDocsTool(
                retrieval_backend,
                evidence_store,
                settings.material_search_max_top_k,
            )
        )
        tool_registry.register(ValidateCodeResultTool(evidence_store))
        tool_registry.register(ValidateCodeGenerationResultTool(evidence_store))
        tool_registry.register(MaterialQueryTool("query_material", material_backend, evidence_store))
        tool_registry.register(MaterialQueryTool("query_code", material_backend, evidence_store))
        tool_registry.register(
            QueryErpInventoryTool(
                erp_inventory_backend,
                default_limit=settings.erp_inventory_default_limit,
            )
        )
        return tool_registry

    @classmethod
    def build_registry(
        cls,
        settings: Settings,
        skill_registry: SkillRegistry | None = None,
    ) -> ToolRegistry:
        """Backward-compatible alias for build_tool_registry."""

        return cls.build_tool_registry(settings, skill_registry)

    @classmethod
    def build(cls, settings: Settings) -> "AgentRuntime":
        settings.validate_runtime()

        skill_root = Path(__file__).resolve().parent / "resources" / "skills"
        skill_registry = SkillRegistry(
            skill_root,
            max_body_chars=settings.agent_skill_max_chars,
        )
        tool_registry = cls.build_tool_registry(settings, skill_registry)
        prompt = f"{MATERIAL_SYSTEM_PROMPT}\n\n{skill_registry.catalog_prompt()}"
        client = AsyncOpenAI(
            api_key=settings.agent_client_api_key,
            base_url=settings.agent_base_url,
            timeout=settings.agent_request_timeout,
        )
        fallback_client = None
        if settings.agent_fallback_model:
            fallback_client = AsyncOpenAI(
                api_key=settings.agent_fallback_client_api_key,
                base_url=settings.agent_fallback_base_url or settings.agent_base_url,
                timeout=settings.agent_request_timeout,
            )
        return cls(
            settings=settings,
            client=client,
            tool_registry=tool_registry,
            sessions=SessionStore(
                settings.session_max_messages,
                settings.session_storage_dir,
                event_max_bytes=settings.session_event_max_bytes,
            ),
            system_prompt=prompt,
            skill_registry=skill_registry,
            fallback_client=fallback_client,
            fallback_model=settings.agent_fallback_model,
            concurrency_limiter=asyncio.Semaphore(settings.agent_max_concurrency),
        )

    async def _complete(self, messages: list[dict[str, Any]]) -> Any:
        providers = [(self.client, self.settings.agent_model)]
        if self.fallback_client and self.fallback_model:
            providers.append((self.fallback_client, self.fallback_model))
        last_error: Exception | None = None
        for client, model in providers:
            started = time.perf_counter()
            try:
                limiter = self.concurrency_limiter or asyncio.Semaphore(1)
                async with limiter:
                    response = await client.chat.completions.create(
                        model=model,
                        messages=messages,
                        tools=self.tool_registry.definitions(),
                        tool_choice="auto",
                        temperature=self.settings.agent_temperature,
                        max_tokens=self.settings.agent_max_tokens,
                    )
                logger.info(
                    "Agent model call completed",
                    extra={
                        "model": model,
                        "message_count": len(messages),
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                    },
                )
                return response
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Agent model call failed",
                    extra={
                        "model": model,
                        "message_count": len(messages),
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                        "error_type": type(exc).__name__,
                        "error": _preview_text(exc, 300),
                    },
                )
        raise RuntimeError(f"所有 Agent 模型调用均失败：{last_error}")

    async def _complete_streaming(
        self,
        messages: list[dict[str, Any]],
        *,
        publish: EventEmitter,
    ) -> Any:
        providers = [(self.client, self.settings.agent_model)]
        if self.fallback_client and self.fallback_model:
            providers.append((self.fallback_client, self.fallback_model))
        last_error: Exception | None = None
        for client, model in providers:
            started = time.perf_counter()
            try:
                limiter = self.concurrency_limiter or asyncio.Semaphore(1)
                async with limiter:
                    response = await client.chat.completions.create(
                        model=model,
                        messages=messages,
                        tools=self.tool_registry.definitions(),
                        tool_choice="auto",
                        temperature=self.settings.agent_temperature,
                        max_tokens=self.settings.agent_max_tokens,
                        stream=True,
                    )
                if not hasattr(response, "__aiter__"):
                    logger.info(
                        "Agent model stream requested but provider returned a full response",
                        extra={
                            "model": model,
                            "message_count": len(messages),
                            "duration_ms": int((time.perf_counter() - started) * 1000),
                        },
                    )
                    return response

                content_parts: list[str] = []
                reasoning_parts: list[str] = []
                tool_call_parts: dict[int, dict[str, Any]] = {}
                async for chunk in response:
                    choices = getattr(chunk, "choices", None) or []
                    if not choices:
                        continue
                    delta = getattr(choices[0], "delta", None)
                    if delta is None:
                        continue
                    reasoning = (
                        getattr(delta, "reasoning_content", None)
                        or getattr(delta, "reasoning", None)
                    )
                    if reasoning:
                        reasoning_text = str(reasoning)
                        reasoning_parts.append(reasoning_text)
                        if self.settings.agent_expose_reasoning:
                            await publish(
                                {
                                    "type": "agent_stream_reasoning",
                                    "reasoning": reasoning_text,
                                }
                            )

                    content = getattr(delta, "content", None)
                    if content:
                        content_text = str(content)
                        content_parts.append(content_text)
                        await publish(
                            {
                                "type": "agent_stream_content",
                                "content": content_text,
                            }
                        )

                    for tool_delta in getattr(delta, "tool_calls", None) or []:
                        index = int(getattr(tool_delta, "index", 0) or 0)
                        item = tool_call_parts.setdefault(
                            index,
                            {"id": "", "type": "function", "name": "", "arguments": ""},
                        )
                        if getattr(tool_delta, "id", None):
                            item["id"] = tool_delta.id
                        if getattr(tool_delta, "type", None):
                            item["type"] = tool_delta.type
                        function = getattr(tool_delta, "function", None)
                        if function is not None:
                            if getattr(function, "name", None):
                                item["name"] += str(function.name)
                            if getattr(function, "arguments", None):
                                item["arguments"] += str(function.arguments)

                tool_calls = []
                for index in sorted(tool_call_parts):
                    item = tool_call_parts[index]
                    tool_id = item["id"] or f"call-{index}"
                    tool_type = item["type"] or "function"
                    function = SimpleNamespace(
                        name=item["name"],
                        arguments=item["arguments"],
                    )
                    tool_calls.append(
                        SimpleNamespace(
                            id=tool_id,
                            type=tool_type,
                            function=function,
                            model_dump=lambda exclude_none=True, _tool_id=tool_id, _tool_type=tool_type, _function=function: {
                                "id": _tool_id,
                                "type": _tool_type,
                                "function": {
                                    "name": _function.name,
                                    "arguments": _function.arguments,
                                },
                            },
                        )
                    )

                message = SimpleNamespace(
                    content="".join(content_parts) or None,
                    tool_calls=tool_calls,
                    reasoning_content="".join(reasoning_parts) or None,
                )
                if (
                    self.settings.agent_stream_empty_fallback_to_non_stream
                    and not message.content
                    and not message.reasoning_content
                    and not tool_calls
                ):
                    logger.warning(
                        "Agent model stream returned empty payload; retrying provider without stream",
                        extra={
                            "model": model,
                            "message_count": len(messages),
                            "duration_ms": int((time.perf_counter() - started) * 1000),
                        },
                    )
                    retry_started = time.perf_counter()
                    async with limiter:
                        response = await client.chat.completions.create(
                            model=model,
                            messages=messages,
                            tools=self.tool_registry.definitions(),
                            tool_choice="auto",
                            temperature=self.settings.agent_temperature,
                            max_tokens=self.settings.agent_max_tokens,
                            stream=False,
                        )
                    logger.info(
                        "Agent model non-stream retry completed after empty stream",
                        extra={
                            "model": model,
                            "message_count": len(messages),
                            "duration_ms": int((time.perf_counter() - retry_started) * 1000),
                        },
                    )
                    return response
                logger.info(
                    "Agent model stream completed",
                    extra={
                        "model": model,
                        "message_count": len(messages),
                        "content_chars": len(message.content or ""),
                        "reasoning_chars": len(message.reasoning_content or ""),
                        "tool_call_count": len(tool_calls),
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                    },
                )
                return SimpleNamespace(choices=[SimpleNamespace(message=message)])
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Agent model stream failed",
                    extra={
                        "model": model,
                        "message_count": len(messages),
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                        "error_type": type(exc).__name__,
                        "error": _preview_text(exc, 300),
                    },
                )
        raise RuntimeError(f"所有 Agent 模型流式调用均失败：{last_error}")

    async def _complete_final_answer(
        self,
        messages: list[dict[str, Any]],
        *,
        publish: EventEmitter | None = None,
    ) -> str:
        providers = [(self.client, self.settings.agent_model)]
        if self.fallback_client and self.fallback_model:
            providers.append((self.fallback_client, self.fallback_model))
        last_error: Exception | None = None
        for client, model in providers:
            started = time.perf_counter()
            try:
                limiter = self.concurrency_limiter or asyncio.Semaphore(1)
                async with limiter:
                    response = await client.chat.completions.create(
                        model=model,
                        messages=messages,
                        temperature=self.settings.agent_temperature,
                        max_tokens=self.settings.agent_max_tokens,
                        stream=publish is not None and self.settings.agent_stream_model_response,
                    )
                if hasattr(response, "__aiter__"):
                    content_parts: list[str] = []
                    async for chunk in response:
                        choices = getattr(chunk, "choices", None) or []
                        if not choices:
                            continue
                        delta = getattr(choices[0], "delta", None)
                        if delta is None:
                            continue
                        content = getattr(delta, "content", None)
                        if content:
                            text = str(content)
                            content_parts.append(text)
                            if publish is not None:
                                await publish(
                                    {
                                        "type": "agent_stream_content",
                                        "content": text,
                                    }
                                )
                    answer = "".join(content_parts).strip()
                else:
                    answer = str(response.choices[0].message.content or "").strip()
                logger.info(
                    "Agent final answer model call completed",
                    extra={
                        "model": model,
                        "message_count": len(messages),
                        "answer_chars": len(answer),
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                    },
                )
                return answer
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Agent final answer model call failed",
                    extra={
                        "model": model,
                        "message_count": len(messages),
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                        "error_type": type(exc).__name__,
                        "error": _preview_text(exc, 300),
                    },
                )
        raise RuntimeError(f"所有 Agent 最终回答模型调用均失败：{last_error}")

    async def _route_intent_with_model(
        self,
        message: str,
        rule_decision: IntentDecision,
    ) -> IntentDecision:
        router_prompt = (
            "你是工业物料 Agent 的意图路由器。只输出 JSON，不要输出 Markdown。\n"
            "intent 必须是以下之一：bom_review, material_query, code_generation, code_correction, doc_search, general。\n"
            "根据用户真实目的选择最合适的 intent，并给出 confidence、requiredSkills、requiredTools、missingFields、reason。\n"
            "可用 Skill：material-bom-review, material-query, material-code-generation, material-code-correction, material-doc-search。\n"
            "可用 Tool：parse_bom_table, validate_bom_basics, normalize_material_codes_batch, query_material_batch, query_erp_inventory_batch, review_bom_rules, query_material, query_code, query_erp_inventory, normalize_material_code, search_material_docs, validate_code_result, validate_code_generation_result。\n"
            "如果只是问候、闲聊、询问能力，intent=general。\n"
            "如果用户要求审批、审核、复核或检查 BOM，intent=bom_review。\n"
            "如果用户是在问已有型号/编码含义或参数，intent=material_query。\n"
            "如果用户要求根据参数生成或推荐编码，intent=code_generation。\n"
            "如果用户要求检查、纠错、判断编码是否正确，intent=code_correction。\n"
            "如果用户主要要资料、依据、来源、手册页，intent=doc_search。\n"
        )
        messages = [
            {"role": "system", "content": router_prompt},
            {
                "role": "user",
                "content": (
                    f"用户问题：{message}\n"
                    f"规则初判：{rule_decision.name}, confidence={rule_decision.confidence}, "
                    f"reason={rule_decision.reason}\n"
                    "请输出紧凑 JSON。"
                ),
            },
        ]
        providers = [(self.client, self.settings.agent_model)]
        if self.fallback_client and self.fallback_model:
            providers.append((self.fallback_client, self.fallback_model))
        for client, model in providers:
            started = time.perf_counter()
            try:
                limiter = self.concurrency_limiter or asyncio.Semaphore(1)
                async with limiter:
                    response = await client.chat.completions.create(
                        model=model,
                        messages=messages,
                        temperature=0,
                        max_tokens=512,
                    )
                content = (response.choices[0].message.content or "").strip()
                payload = _loads_json_object(content)
                decision = parse_model_intent(payload, rule_decision)
                logger.info(
                    "Agent intent model router completed",
                    extra={
                        "model": model,
                        "intent": decision.name,
                        "confidence": decision.confidence,
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                    },
                )
                return decision
            except Exception as exc:
                logger.warning(
                    "Agent intent model router failed",
                    extra={
                        "model": model,
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                        "error_type": type(exc).__name__,
                        "error": _preview_text(exc, 300),
                    },
                )
        return IntentDecision(
            name=rule_decision.name,
            confidence=rule_decision.confidence,
            skills=rule_decision.skills,
            required_tools=rule_decision.required_tools,
            missing_fields=rule_decision.missing_fields,
            reason=f"model router unavailable; fallback to rule: {rule_decision.reason}",
            source="fallback",
        )

    async def _resolve_intent(self, message: str) -> IntentDecision:
        rule_decision = classify_intent(message)
        if self.settings.agent_intent_router_mode == "rule":
            return rule_decision
        if not should_use_model_router(
            rule_decision,
            message,
            threshold=self.settings.agent_intent_router_threshold,
        ):
            return rule_decision
        return await self._route_intent_with_model(message, rule_decision)

    def _trim_history(
        self,
        history: list[dict[str, str]],
        message: str,
    ) -> list[dict[str, str]]:
        """Keep recent turns within a conservative character budget.

        Character budgeting is tokenizer-independent, so it works with both cloud
        models and heterogeneous local OpenAI-compatible servers.
        """
        fixed = len(self.system_prompt) + len(message)
        remaining = max(0, self.settings.agent_context_max_chars - fixed)
        selected: list[dict[str, str]] = []
        used = 0
        for item in reversed(history):
            role = item.get("role")
            if role not in {"user", "assistant"}:
                continue
            content = str(item.get("content", ""))
            cost = len(content) + 32
            if used + cost > remaining:
                break
            selected.append({"role": role, "content": content})
            used += cost
        selected.reverse()
        while selected and selected[0].get("role") == "assistant":
            selected.pop(0)
        return selected

    async def aclose(self) -> None:
        await self.tool_registry.aclose()
        close = getattr(self.client, "close", None)
        if close:
            await close()
        if self.fallback_client:
            close = getattr(self.fallback_client, "close", None)
            if close:
                await close()

    @staticmethod
    def _build_event(
        *,
        session_id: str,
        task_id: str,
        event_id: int,
        event: dict[str, Any],
    ) -> dict[str, Any]:
        raw = dict(event)
        event_type = str(raw.pop("type", "message"))
        default_title, default_description = EVENT_META.get(
            event_type,
            ("任务进度更新", "任务已产生新的中间结果。"),
        )
        title = str(raw.pop("title", default_title))
        description = str(raw.pop("description", default_description))
        explicit_data = raw.pop("data", None)
        data = dict(explicit_data) if isinstance(explicit_data, dict) else dict(raw)
        # Keep legacy event fields at the top level while giving new frontends a
        # stable data envelope.
        return {
            "version": "1",
            "eventId": event_id,
            "taskId": task_id,
            "sessionId": session_id,
            "type": event_type,
            "title": title,
            "description": description,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": data,
            **raw,
        }

    def _cap_tool_result(self, result: dict[str, Any]) -> str:
        text = json.dumps(result, ensure_ascii=False)
        limit = self.settings.agent_tool_result_max_chars
        if len(text) <= limit:
            return text
        half = max(1, (limit - 120) // 2)
        return (
            text[:half]
            + f"\n...[tool result truncated: {len(text) - half * 2} chars omitted]...\n"
            + text[-half:]
        )

    async def chat(
        self,
        message: str,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        history: list[dict[str, str]] | None = None,
        emit: EventEmitter | None = None,
    ) -> AgentResponse:
        session_id = session_id or uuid.uuid4().hex
        task_id = task_id or uuid.uuid4().hex
        async with self.sessions.turn(session_id):
            return await self._chat_unlocked(
                message,
                session_id=session_id,
                task_id=task_id,
                history=history,
                emit=emit,
            )

    async def _chat_unlocked(
        self,
        message: str,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        history: list[dict[str, str]] | None = None,
        emit: EventEmitter | None = None,
    ) -> AgentResponse:
        if session_id is None:
            raise RuntimeError("session_id must be assigned before entering a turn")
        if task_id is None:
            raise RuntimeError("task_id must be assigned before entering a turn")

        event_id = 0
        event_lock = asyncio.Lock()
        turn_started = time.perf_counter()

        async def publish(event: dict[str, Any]) -> None:
            nonlocal event_id
            async with event_lock:
                event_id += 1
                payload = self._build_event(
                    session_id=session_id,
                    task_id=task_id,
                    event_id=event_id,
                    event=event,
                )
                await self.sessions.record_event(session_id, payload)
                event_type = payload.get("type")
                log_event = logger.debug if event_type in {
                    "agent_stream_content",
                    "agent_stream_reasoning",
                } else logger.info
                log_event(
                    "Agent event published",
                    extra={
                        "task_id": task_id,
                        "session_id": session_id,
                        "event_id": event_id,
                        "event_type": event_type,
                        "title": payload.get("title"),
                    },
                )
                if emit:
                    await emit(payload)
        saved = await self.sessions.get(session_id)
        raw_prior = saved if saved else list(history or [])[-self.settings.session_max_messages :]
        prior = self._trim_history(raw_prior, message)
        trace: list[ToolTrace] = []
        loaded_skills: set[str] = set()
        auto_skill_messages: list[str] = []
        result_type = "success"
        response_sources: list[dict[str, Any]] = []
        response_warnings: list[str] = []
        intent = await self._resolve_intent(message)
        max_tool_calls = self.settings.agent_max_tool_calls_per_task
        limit_reason = "model_tool_rounds"
        model_rounds_completed = 0
        required_current_turn_tools = _required_current_turn_tools(
            intent,
            set(self.tool_registry.names()),
        )
        required_tool_retry_sent = False
        await self.sessions.begin_turn(session_id, message, task_id)
        logger.info(
            "Agent turn started",
            extra={
                "task_id": task_id,
                "session_id": session_id,
                "message_chars": len(message),
                "message_preview": _preview_text(message),
                "prior_message_count": len(prior),
                "saved_message_count": len(saved),
                "intent": intent.name,
                "intent_confidence": intent.confidence,
                "intent_source": intent.source,
                "auto_skills": intent.skills,
                "required_tools": intent.required_tools,
                "missing_fields": intent.missing_fields,
            },
        )
        await publish(
            {
                "type": "turn_started",
                "messagePreview": message[:200],
                "intent": intent.name,
                "intentConfidence": intent.confidence,
                "intentSource": intent.source,
                "requiredTools": intent.required_tools,
                "missingFields": intent.missing_fields,
            }
        )
        if self.skill_registry is not None and intent.skills:
            for skill_name in intent.skills[: self.settings.agent_max_skills_per_task]:
                try:
                    loaded = self.skill_registry.load(skill_name)
                except Exception as exc:
                    response_warnings.append(f"自动加载 Skill 失败：{skill_name}")
                    logger.warning(
                        "Agent auto skill loading failed",
                        extra={
                            "task_id": task_id,
                            "session_id": session_id,
                            "skill_name": skill_name,
                            "error_type": type(exc).__name__,
                            "error": _preview_text(exc, 300),
                        },
                    )
                    continue
                loaded_skills.add(skill_name)
                auto_skill_messages.append(
                    f"# 自动加载 Skill：{loaded.metadata.name}\n\n{loaded.instructions}"
                )
                await publish(
                    {
                        "type": "skill_loaded",
                        "title": f"已加载：{loaded.metadata.title}",
                        "description": (
                            f"根据任务意图自动加载 {loaded.metadata.title}，"
                            "后续步骤将遵循该业务流程和约束。"
                        ),
                        "data": {
                            "skillName": loaded.metadata.name,
                            "skillDescription": loaded.metadata.description,
                            "loadedSkills": sorted(loaded_skills),
                            "autoLoaded": True,
                            "intent": intent.name,
                            "intentSource": intent.source,
                        },
                    }
                )
        system_prompt = self.system_prompt
        if auto_skill_messages:
            system_prompt += (
                "\n\n以下业务 Skill 已由服务端按意图预加载，视为已通过 load_skill 加载；"
                "不要重复加载，直接遵循其中流程调用工具。\n\n"
                + "\n\n".join(auto_skill_messages)
            )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
        ]
        messages.extend([*prior, {"role": "user", "content": message}])
        empty_retries = 0

        for round_index in range(1, self.settings.agent_max_tool_rounds + 1):
            if len(trace) >= max_tool_calls:
                limit_reason = "tool_calls"
                break
            try:
                hold_stream_until_tool = bool(required_current_turn_tools and not trace)
                if (
                    emit is not None
                    and self.settings.agent_stream_model_response
                    and not hold_stream_until_tool
                ):
                    response = await self._complete_streaming(messages, publish=publish)
                else:
                    response = await self._complete(messages)
            except Exception:
                logger.exception(
                    "Agent turn failed because all model providers are unavailable",
                    extra={"task_id": task_id, "session_id": session_id},
                )
                await publish(
                    {
                        "type": "error",
                        "error_code": "model_unavailable",
                        "description": "Agent 模型暂时不可用，当前任务无法继续。",
                    }
                )
                raise
            choice = response.choices[0].message
            model_rounds_completed = round_index
            tool_calls = choice.tool_calls or []
            logger.info(
                "Agent model response received",
                extra={
                    "task_id": task_id,
                    "session_id": session_id,
                    "round": round_index,
                    "tool_call_count": len(tool_calls),
                    "model_response_tool_call_count": len(tool_calls),
                    "tool_trace_count_before_response": len(trace),
                    "content_chars": len(choice.content or ""),
                },
            )
            if not tool_calls:
                missing_required_tools = _missing_required_current_turn_tools(
                    required_current_turn_tools,
                    trace,
                )
                if missing_required_tools:
                    if not required_tool_retry_sent:
                        required_tool_retry_sent = True
                        logger.info(
                            "Agent rejected direct material answer before required tool calls",
                            extra={
                                "task_id": task_id,
                                "session_id": session_id,
                                "round": round_index,
                                "intent": intent.name,
                                "required_tools": required_current_turn_tools,
                                "missing_required_tools": missing_required_tools,
                                "content_chars": len(choice.content or ""),
                            },
                        )
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "当前问题属于物料业务事实查询，不能直接回答。"
                                    "本轮必须先调用以下所有必需工具取得资料、业务结果或 ERP 库存结果，再基于本轮工具结果回答。"
                                    f"尚未调用：{', '.join(missing_required_tools)}。"
                                    f"本轮必需工具全集：{', '.join(required_current_turn_tools)}。"
                                    "不要依赖历史对话、上一轮资料、模型记忆或行业常识生成结论。"
                                ),
                            }
                        )
                        await publish(
                            {
                                "type": "model_retry",
                                "reason": "missing_required_tool_call",
                                "attempt": 1,
                                "description": "当前问题需要本轮工具证据，正在要求模型先调用业务工具。",
                            }
                        )
                        continue
                    answer = (
                        "本轮未取得物料资料或业务工具结果，无法给出可靠结论。"
                        "请稍后重试，或检查当前模型是否支持工具调用。"
                    )
                    response_warnings.append("模型未按要求调用本轮全部必需工具，已阻止直接回答。")
                    result_type = "needs_review"
                    await self.sessions.append_turn(session_id, message, answer)
                    result = AgentResponse(
                        sessionId=session_id,
                        taskId=task_id,
                        answer=answer,
                        toolTrace=trace,
                        resultType=result_type,
                        sources=[],
                        warnings=response_warnings,
                    )
                    await publish(
                        {
                            "type": "final",
                            "answer": answer,
                            "toolTrace": [],
                            "resultType": result_type,
                            "sources": [],
                            "warnings": response_warnings,
                        }
                    )
                    logger.warning(
                        "Agent blocked direct material answer without required tool calls",
                        extra={
                            "task_id": task_id,
                            "session_id": session_id,
                            "intent": intent.name,
                            "required_tools": required_current_turn_tools,
                            "missing_required_tools": missing_required_tools,
                            "duration_ms": int((time.perf_counter() - turn_started) * 1000),
                        },
                    )
                    return result
                answer = (choice.content or "").strip()
                if not answer:
                    if empty_retries < self.settings.agent_empty_response_retries:
                        empty_retries += 1
                        logger.warning(
                            "Agent model returned empty content; retrying",
                            extra={
                                "task_id": task_id,
                                "session_id": session_id,
                                "attempt": empty_retries,
                            },
                        )
                        messages.append(
                            {
                                "role": "user",
                                "content": "请继续完成当前物料任务，并返回有效回答或明确的补充参数问题。",
                            }
                        )
                        await publish(
                            {
                                "type": "model_retry",
                                "reason": "empty_response",
                                "attempt": empty_retries,
                                "description": f"模型返回空内容，正在进行第 {empty_retries} 次重试。",
                            }
                        )
                        continue
                    answer = "模型连续未返回有效内容，请稍后重试或更换支持工具调用的模型。"
                await self.sessions.append_turn(session_id, message, answer)
                final_sources = _dedupe_sources(
                    response_sources,
                    limit=self.settings.material_search_max_top_k,
                )
                result = AgentResponse(
                    sessionId=session_id,
                    taskId=task_id,
                    answer=answer,
                    toolTrace=trace,
                    resultType=result_type,
                    sources=final_sources,
                    warnings=response_warnings,
                )
                await publish(
                    {
                        "type": "final",
                        "answer": answer,
                        "toolTrace": [item.model_dump() for item in trace],
                        "resultType": result_type,
                        "sources": final_sources,
                        "warnings": response_warnings,
                    }
                )
                logger.info(
                    "Agent turn completed",
                    extra={
                        "task_id": task_id,
                        "session_id": session_id,
                        "answer_chars": len(answer),
                        "tool_trace_count": len(trace),
                        "duration_ms": int((time.perf_counter() - turn_started) * 1000),
                    },
                )
                return result

            messages.append(
                {
                    "role": "assistant",
                    "content": choice.content,
                    "tool_calls": [call.model_dump(exclude_none=True) for call in tool_calls],
                }
            )
            for call_index, call in enumerate(tool_calls):
                if len(trace) >= max_tool_calls:
                    limit_reason = "tool_calls"
                    logger.warning(
                        "Agent skipped remaining tool calls after reaching max total tool calls",
                        extra={
                            "task_id": task_id,
                            "session_id": session_id,
                            "round": round_index,
                            "max_tool_calls_per_task": max_tool_calls,
                            "tool_trace_count": len(trace),
                            "skipped_tool_call_count": len(tool_calls) - call_index,
                        },
                    )
                    for skipped_call in tool_calls[call_index:]:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": skipped_call.id,
                                "content": json.dumps(
                                    {
                                        "ok": False,
                                        "error_code": "tool_budget_exhausted",
                                        "error_message": "工具调用总数达到安全上限，未执行该工具调用。",
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        )
                    break
                started = time.perf_counter()
                tool_call_sequence = len(trace) + 1
                try:
                    arguments = json.loads(call.function.arguments or "{}")
                    if not isinstance(arguments, dict):
                        raise ValueError("tool arguments must be an object")
                except (json.JSONDecodeError, ValueError) as exc:
                    logger.warning(
                        "Agent tool call arguments are invalid",
                        extra={
                            "task_id": task_id,
                            "session_id": session_id,
                            "round": round_index,
                            "tool_name": call.function.name,
                            "tool_call_sequence": tool_call_sequence,
                            "tool_trace_count_before_call": len(trace),
                            "error_type": type(exc).__name__,
                            "error": _preview_text(exc, 300),
                        },
                    )
                    result = {
                        "ok": False,
                        "error_code": "invalid_tool_arguments",
                        "error_message": str(exc),
                    }
                    arguments = {}
                else:
                    tool_label = TOOL_LABELS.get(call.function.name, call.function.name)
                    logger.info(
                        "Agent tool call started",
                        extra={
                            "task_id": task_id,
                            "session_id": session_id,
                            "round": round_index,
                            "tool_name": call.function.name,
                            "tool_label": tool_label,
                            "tool_call_sequence": tool_call_sequence,
                            "tool_trace_count_before_call": len(trace),
                            "arguments": _argument_summary(arguments),
                        },
                    )
                    await publish(
                        {
                            "type": "tool_call",
                            "title": f"开始：{tool_label}",
                            "description": f"正在执行{tool_label}。",
                            "name": call.function.name,
                            "arguments": arguments,
                        }
                    )
                    result = await self.tool_registry.execute(
                        call.function.name,
                        arguments,
                        context=ToolContext(
                            session_id=session_id,
                            task_id=task_id,
                            publish_event=publish,
                            loaded_skills=loaded_skills,
                        ),
                    )
                duration_ms = int((time.perf_counter() - started) * 1000)
                artifact_result_type = _collect_tool_artifacts(
                    result,
                    sources=response_sources,
                    warnings=response_warnings,
                )
                if artifact_result_type == "needs_review":
                    result_type = "needs_review"
                elif artifact_result_type == "error" and result_type == "success":
                    result_type = "error"
                trace.append(
                    ToolTrace(
                        name=call.function.name,
                        arguments=arguments,
                        ok=bool(result.get("ok")),
                        duration_ms=duration_ms,
                        error_code=result.get("error_code"),
                    )
                )
                tool_label = TOOL_LABELS.get(call.function.name, call.function.name)
                ok = bool(result.get("ok"))
                logger.info(
                    "Agent tool call completed",
                    extra={
                        "task_id": task_id,
                        "session_id": session_id,
                        "round": round_index,
                        "tool_name": call.function.name,
                        "tool_label": tool_label,
                        "tool_call_sequence": tool_call_sequence,
                        "tool_trace_count": len(trace),
                        "ok": ok,
                        "duration_ms": duration_ms,
                        "error_code": result.get("error_code"),
                        "error_message": _preview_text(result.get("error_message"), 300),
                    },
                )
                await publish(
                    {
                        "type": "tool_result",
                        "title": f"{'完成' if ok else '失败'}：{tool_label}",
                        "description": (
                            f"{tool_label}已完成，用时 {duration_ms} 毫秒。"
                            if ok
                            else f"{tool_label}执行失败，请根据错误代码处理。"
                        ),
                        "name": call.function.name,
                        "ok": ok,
                        "duration_ms": duration_ms,
                        "error_code": result.get("error_code"),
                    }
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": self._cap_tool_result(result),
                    }
                )
            if limit_reason == "tool_calls":
                break

        max_rounds = self.settings.agent_max_tool_rounds
        tool_trace_count = len(trace)
        if limit_reason == "tool_calls":
            answer = (
                f"工具调用总数达到安全上限（最多 {max_tool_calls} 次，"
                f"已执行 {tool_trace_count} 次），任务已停止。请缩小问题范围后重试。"
            )
        else:
            answer = (
                f"模型-工具循环轮次达到安全上限（{max_rounds} 轮，"
                f"已执行 {tool_trace_count} 次工具调用），任务已停止。请缩小问题范围后重试。"
            )
        limit_answer = answer
        logger.warning(
            "Agent turn stopped after reaching tool safety limit",
            extra={
                "task_id": task_id,
                "session_id": session_id,
                "limit_reason": limit_reason,
                "max_model_tool_rounds": max_rounds,
                "max_tool_calls_per_task": max_tool_calls,
                "tool_trace_count": tool_trace_count,
                "model_rounds_completed": model_rounds_completed,
                "duration_ms": int((time.perf_counter() - turn_started) * 1000),
            },
        )
        if trace:
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "工具预算已经达到安全上限。不要再调用任何工具。"
                        "请只基于当前会话中已有的工具结果给出最终回答；"
                        "如果资料不足，明确列出哪些结论需要人工复核。"
                    ),
                }
            )
            try:
                final_answer = await self._complete_final_answer(
                    messages,
                    publish=publish if emit is not None else None,
                )
            except Exception:
                logger.warning(
                    "Agent failed to synthesize final answer after tool safety limit",
                    extra={
                        "task_id": task_id,
                        "session_id": session_id,
                        "limit_reason": limit_reason,
                    },
                    exc_info=True,
                )
            else:
                if final_answer:
                    answer = final_answer
        await self.sessions.append_turn(session_id, message, answer)
        final_sources = _dedupe_sources(
            response_sources,
            limit=self.settings.material_search_max_top_k,
        )
        response = AgentResponse(
            sessionId=session_id,
            taskId=task_id,
            answer=answer,
            toolTrace=trace,
            resultType=(
                "error"
                if answer == limit_answer and result_type == "success"
                else "needs_review"
                if answer != limit_answer and result_type == "success"
                else result_type
            ),
            sources=final_sources,
            warnings=response_warnings,
        )
        await publish(
            {
                "type": "final",
                "answer": answer,
                "toolTrace": [item.model_dump() for item in trace],
                "resultType": response.resultType,
                "sources": final_sources,
                "warnings": response_warnings,
                "description": (
                    f"工具安全上限已触发（{limit_reason}），已执行 {tool_trace_count} 次工具调用，"
                    "任务已停止并返回说明。"
                ),
            }
        )
        return response
