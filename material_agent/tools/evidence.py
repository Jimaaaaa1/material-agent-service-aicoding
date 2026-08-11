from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sys
from abc import ABC, abstractmethod
from collections import OrderedDict
from pathlib import Path
from typing import Any, Literal

import httpx

from material_agent.config import Settings
from material_agent.schemas import RetrievalEvidence, RetrievalToolResult
from material_agent.tools.base import Tool, ToolContext


logger = logging.getLogger(__name__)

CHAR_REPLACEMENTS: dict[str, tuple[str, str]] = {
    "\\": ("/", "分隔符统一为半角斜杠 /"),
    "／": ("/", "分隔符统一为半角斜杠 /"),
    "∕": ("/", "分隔符统一为半角斜杠 /"),
    "⁄": ("/", "分隔符统一为半角斜杠 /"),
    "‐": ("-", "短横杠统一为半角 -"),
    "‑": ("-", "短横杠统一为半角 -"),
    "‒": ("-", "短横杠统一为半角 -"),
    "–": ("-", "短横杠统一为半角 -"),
    "—": ("-", "短横杠统一为半角 -"),
    "−": ("-", "短横杠统一为半角 -"),
    "﹣": ("-", "短横杠统一为半角 -"),
    "－": ("-", "短横杠统一为半角 -"),
    "✕": ("×", "乘号统一为 ×"),
    "✖": ("×", "乘号统一为 ×"),
    "⨯": ("×", "乘号统一为 ×"),
    "＝": ("=", "等号统一为半角 ="),
    ",": ("，", "逗号统一为中文逗号 ，"),
    "､": ("，", "逗号统一为中文逗号 ，"),
    "﹐": ("，", "逗号统一为中文逗号 ，"),
    "．": (".", "小数点统一为半角 ."),
    "｡": (".", "小数点统一为半角 ."),
    "﹑": ("、", "顿号统一为 、"),
    "＋": ("+", "加号统一为半角 +"),
    "﹢": ("+", "加号统一为半角 +"),
    "Φ": ("φ", "直径符号统一为小写 φ"),
    "Ø": ("φ", "直径符号统一为小写 φ"),
    "ø": ("φ", "直径符号统一为小写 φ"),
    "⌀": ("φ", "直径符号统一为小写 φ"),
    "ⅰ": ("Ⅰ", "罗马字符统一为 Ⅰ/Ⅱ/Ⅲ"),
    "ⅱ": ("Ⅱ", "罗马字符统一为 Ⅰ/Ⅱ/Ⅲ"),
    "ⅲ": ("Ⅲ", "罗马字符统一为 Ⅰ/Ⅱ/Ⅲ"),
}

_ALLOWED_CODE_PUNCTUATION = frozenset("-_/×+.,，、=φⅠⅡⅢ ")
_MODEL_CODE_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])"
    r"[A-Za-z]{2,}[A-Za-z0-9Xx×＊*□\-_/+.]{1,63}"
    r"(?![A-Za-z0-9])"
)


def _append_unique_change(
    changes: list[dict[str, str]],
    original: str,
    corrected: str,
    rule: str,
) -> None:
    item = {
        "original": original,
        "corrected": corrected,
        "rule": rule,
        "source": "fixed_symbol",
    }
    if item not in changes:
        changes.append(item)


def normalize_fixed_symbols(code: str) -> tuple[str, list[dict[str, str]]]:
    """Apply the auditable enterprise character rules without structural guessing."""

    value = str(code).strip()
    output: list[str] = []
    changes: list[dict[str, str]] = []
    for char in value:
        if "！" <= char <= "～":
            half_width = chr(ord(char) - 0xFEE0)
            replacement, rule = CHAR_REPLACEMENTS.get(
                half_width,
                (half_width, "全角字符统一为对应半角字符"),
            )
        else:
            replacement, rule = CHAR_REPLACEMENTS.get(char, (char, ""))
        output.append(replacement)
        if replacement != char:
            _append_unique_change(changes, char, replacement, rule)

    normalized = "".join(output)
    collapsed = re.sub(r"\s+", " ", normalized).strip()
    if collapsed != normalized:
        _append_unique_change(
            changes,
            "连续/首尾空白",
            "单个半角空格",
            "空格只保留一个半角空格",
        )
    return collapsed, changes


def _code_compare_key(value: str) -> str:
    text = str(value).upper().replace("×", "X").replace("＊", "*")
    return re.sub(r"[^A-Z0-9*□]", "", text)


def extract_material_code_mentions(text: str) -> list[str]:
    """Extract likely material-code tokens from user/tool text."""

    codes: list[str] = []
    seen: set[str] = set()
    for match in _MODEL_CODE_PATTERN.finditer(str(text or "")):
        raw = match.group(0).strip("-_/+.\n\t")
        key = _code_compare_key(raw)
        if len(key) < 4 or not re.search(r"[A-Z]", key) or not re.search(r"\d", key):
            continue
        if key in seen:
            continue
        seen.add(key)
        codes.append(raw)
    return codes


def code_only_query(text: str) -> str:
    codes = extract_material_code_mentions(text)
    return " ".join(codes)


def has_structured_code_match(result: RetrievalToolResult) -> bool:
    for evidence in result.evidences:
        method = str(evidence.match_method or "").lower()
        if method in {"exact", "partial"} or method.startswith("series"):
            return True
    return False


def fallback_code_query(query: str, result: RetrievalToolResult) -> str | None:
    code_query = code_only_query(query)
    if not code_query:
        return None
    if str(query or "").strip() == code_query:
        return None
    if not result.ok or not result.evidences or not result.sufficient:
        return code_query
    if not has_structured_code_match(result):
        return code_query
    return None


def should_use_retry_result(
    original: RetrievalToolResult,
    retry: RetrievalToolResult,
) -> bool:
    if not retry.ok or not retry.evidences:
        return False
    if not original.ok or not original.evidences or not original.sufficient:
        return True
    return False


def _suspicious_characters(code: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for position, char in enumerate(code):
        if char.isalnum() or char in _ALLOWED_CODE_PUNCTUATION:
            continue
        result.append(
            {
                "character": char,
                "position": position,
                "reason": "字符不在固定规范字符集合中，必须结合型号规则判断",
            }
        )
    return result


def _score(value: Any) -> int:
    try:
        return max(0, min(100, int(float(str(value or 0).rstrip("%")))))
    except (TypeError, ValueError):
        return 0


def _page(value: Any) -> int | None:
    try:
        return int(value) if value is not None and str(value).strip() else None
    except (TypeError, ValueError):
        return None


def _evidence_id(source: str, page: int | None, content: str) -> str:
    raw = f"{source}\x1f{page}\x1f{content}".encode("utf-8", errors="replace")
    return f"ev_{hashlib.sha256(raw).hexdigest()[:20]}"


class EvidenceStore:
    """Bounded, per-session evidence ledger used by the deterministic validator."""

    def __init__(self, max_sessions: int = 512, max_ids_per_session: int = 128) -> None:
        self.max_sessions = max_sessions
        self.max_ids_per_session = max_ids_per_session
        self._items: OrderedDict[str, OrderedDict[str, None]] = OrderedDict()
        self._lock = asyncio.Lock()

    async def record(self, session_id: str, evidence_ids: list[str]) -> None:
        async with self._lock:
            bucket = self._items.pop(session_id, OrderedDict())
            for evidence_id in evidence_ids:
                bucket.pop(evidence_id, None)
                bucket[evidence_id] = None
            while len(bucket) > self.max_ids_per_session:
                bucket.popitem(last=False)
            self._items[session_id] = bucket
            while len(self._items) > self.max_sessions:
                self._items.popitem(last=False)

    async def missing(self, session_id: str, evidence_ids: list[str]) -> list[str]:
        async with self._lock:
            bucket = self._items.get(session_id, {})
            return [item for item in evidence_ids if item not in bucket]


class RetrievalBackend(ABC):
    @abstractmethod
    async def search(
        self,
        *,
        query: str,
        top_k: int,
    ) -> RetrievalToolResult:
        raise NotImplementedError

    async def aclose(self) -> None:
        return None


class HttpRetrievalBackend(RetrievalBackend):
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

    async def search(
        self,
        *,
        query: str,
        top_k: int,
    ) -> RetrievalToolResult:
        headers = {"Accept": "application/json"}
        if self.settings.material_api_key:
            headers["X-API-Key"] = self.settings.material_api_key
        try:
            response = await self.client.post(
                self.settings.material_search_endpoint,
                headers=headers,
                json={"query": query, "topK": top_k},
            )
            if response.status_code == 404:
                return RetrievalToolResult(
                    ok=False,
                    query=query,
                    error_code="retrieval_endpoint_unavailable",
                    error_message=(
                        "物料服务未提供纯检索接口；请实现 /api/v1/searchMaterialDocs "
                        "或在本地联调时使用 MATERIAL_TOOL_BACKEND=local"
                    ),
                )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            return RetrievalToolResult(
                ok=False,
                query=query,
                error_code="retrieval_http_status",
                error_message=f"纯检索 API 返回 HTTP {exc.response.status_code}",
            )
        except httpx.HTTPError as exc:
            return RetrievalToolResult(
                ok=False,
                query=query,
                error_code="retrieval_unavailable",
                error_message=f"无法访问纯检索 API：{exc}",
            )
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return RetrievalToolResult(
                ok=False,
                query=query,
                error_code="retrieval_invalid_response",
                error_message=f"纯检索 API 返回格式无效：{exc}",
            )

        if not isinstance(payload, dict) or payload.get("status", 1) != 1:
            return RetrievalToolResult(
                ok=False,
                query=query,
                error_code="retrieval_api_error",
                error_message=str(payload.get("info", "纯检索 API 返回失败状态"))
                if isinstance(payload, dict)
                else "纯检索 API JSON 顶层必须是对象",
            )
        data = payload.get("data", {})
        if isinstance(data, list):
            data = data[0] if data else {}
        if not isinstance(data, dict):
            data = {}
        raw_evidences = data.get("evidences") or data.get("referenceList") or []
        if not isinstance(raw_evidences, list):
            raw_evidences = []
        evidences: list[RetrievalEvidence] = []
        for item in raw_evidences[:top_k]:
            if not isinstance(item, dict):
                continue
            source = str(item.get("source", "unknown"))
            page = _page(item.get("page") or item.get("pageNumber"))
            content = str(item.get("content") or item.get("excerpt") or "").strip()
            content = content[: self.settings.material_search_max_content_chars]
            evidences.append(
                RetrievalEvidence(
                    evidence_id=str(item.get("evidenceId") or _evidence_id(source, page, content)),
                    source=source,
                    page=page,
                    content=content,
                    relevance=_score(item.get("relevance")),
                    document_type=item.get("documentType"),
                    match_method=item.get("matchMethod"),
                    image=str(item.get("image") or "") or None,
                    pdf=str(item.get("pdf") or item.get("pdfUrl") or "") or None,
                )
            )
        useful_evidence = any(item.content.strip() for item in evidences)
        raw_warnings = data.get("warnings") or []
        if not isinstance(raw_warnings, list):
            raw_warnings = [raw_warnings]
        warnings = [str(item) for item in raw_warnings]
        if evidences and not useful_evidence:
            warnings.append("检索结果没有正文摘要，不能用于知识分析")
        return RetrievalToolResult(
            ok=True,
            query=str(data.get("query") or query),
            evidences=evidences,
            sufficient=bool(data.get("sufficient", useful_evidence)) and useful_evidence,
            warnings=warnings,
        )


class LocalRetrievalBackend(RetrievalBackend):
    """Lazy adapter around material_ai_project's public get_sources method."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.project_path = settings.material_local_project_path.resolve()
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

    async def search(
        self,
        *,
        query: str,
        top_k: int,
    ) -> RetrievalToolResult:
        try:
            service = self._load_service()
            docs = await service.get_sources(query, history=[])
        except Exception as exc:
            return RetrievalToolResult(
                ok=False,
                query=query,
                error_code="local_retrieval_error",
                error_message=f"本地物料检索失败：{exc}",
            )

        evidences: list[RetrievalEvidence] = []
        for doc in list(docs)[:top_k]:
            metadata = getattr(doc, "metadata", {}) or {}
            source = str(metadata.get("source", "unknown"))
            page = _page(metadata.get("page") or metadata.get("page_number"))
            content = " ".join(str(getattr(doc, "page_content", "")).split())
            content = content[: self.settings.material_search_max_content_chars]
            evidences.append(
                RetrievalEvidence(
                    evidence_id=_evidence_id(source, page, content),
                    source=source,
                    page=page,
                    content=content,
                    relevance=_score(metadata.get("relevance_score")),
                    document_type=metadata.get("document_type"),
                    match_method=metadata.get("match_method"),
                    image=None,
                    pdf=None,
                )
            )
        return RetrievalToolResult(
            ok=True,
            query=query,
            evidences=evidences,
            sufficient=bool(evidences),
            warnings=[] if evidences else ["未检索到可用于判断的资料"],
        )


class NormalizeMaterialCodeTool(Tool):
    name = "normalize_material_code"
    description = (
        "按企业固定字符规则规范物料编码并标记可疑字符；只处理确定性字符，不判断字段结构。"
        "输入必须是用户提供的原始编码，不得预先改写。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": "用户输入的原始物料编码或型号",
                "minLength": 1,
                "maxLength": 200,
            }
        },
        "required": ["code"],
        "additionalProperties": False,
    }

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return {"material-code-correction"}

    async def execute(
        self,
        code: str,
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        normalized, changes = normalize_fixed_symbols(code)
        suspicious = _suspicious_characters(normalized)
        payload = {
            "ok": True,
            "original_code": code,
            "normalized_code": normalized,
            "changes": changes,
            "suspicious_characters": suspicious,
        }
        if context is not None:
            await context.publish(
                "normalization_completed",
                title="编码规范化完成",
                description=(
                    f"已完成固定字符规范化，共记录 {len(changes)} 项变化，"
                    f"发现 {len(suspicious)} 个需要结合资料判断的可疑字符。"
                ),
                data=payload,
            )
        return payload


class SearchMaterialDocsTool(Tool):
    name = "search_material_docs"
    description = (
        "从物料知识库检索原始资料证据，不生成最终答案。可用于物料解析、编码生成和编码纠错。"
    )

    def __init__(
        self,
        backend: RetrievalBackend,
        evidence_store: EvidenceStore,
        max_top_k: int,
    ) -> None:
        self.backend = backend
        self.evidence_store = evidence_store
        self.max_top_k = max_top_k
        self.parameters = {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "完整检索词，保留型号、系列和关键参数",
                    "minLength": 1,
                    "maxLength": 2000,
                },
                "top_k": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": max_top_k,
                    "default": 5,
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        }

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return {
            "material-code-correction",
            "material-code-generation",
            "material-query",
            "material-doc-search",
        }

    async def execute(
        self,
        query: str,
        top_k: int = 5,
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        query = str(query).strip()
        if not query:
            return {
                "ok": False,
                "error_code": "invalid_arguments",
                "error_message": "query 不能为空",
            }
        try:
            top_k = max(1, min(int(top_k), self.max_top_k))
        except (TypeError, ValueError):
            return {
                "ok": False,
                "error_code": "invalid_arguments",
                "error_message": "top_k 必须是整数",
            }
        if context is not None:
            await context.publish(
                "retrieval_started",
                title="开始检索物料资料",
                description=f"正在检索知识库，计划返回最多 {top_k} 条证据。",
                data={"query": query, "topK": top_k},
            )
        result = await self.backend.search(query=query, top_k=top_k)
        retry_query = fallback_code_query(query, result)
        if retry_query is not None:
            logger.info(
                "Search material docs retry with code-only query",
                extra={
                    "original_query": query,
                    "retry_query": retry_query,
                    "first_ok": result.ok,
                    "first_evidence_count": len(result.evidences),
                    "first_sufficient": result.sufficient,
                },
            )
            if context is not None:
                await context.publish(
                    "retrieval_retry_started",
                    title="纯编码补充检索",
                    description="首轮检索证据不足，正在使用物料编码重新检索。",
                    data={"query": retry_query, "originalQuery": query, "topK": top_k},
                )
            retry_result = await self.backend.search(query=retry_query, top_k=top_k)
            if should_use_retry_result(result, retry_result):
                retry_result.warnings.append("首轮检索证据不足，已使用纯编码补充检索")
                result = retry_result
        if result.ok and context is not None:
            await self.evidence_store.record(
                context.session_id,
                [item.evidence_id for item in result.evidences],
            )
        payload = result.model_dump(exclude_none=True)
        if context is not None:
            public_evidences = [
                {
                    "evidenceId": item.evidence_id,
                    "source": item.source,
                    "page": item.page,
                    "relevance": item.relevance,
                    "excerpt": item.content[:300],
                    "documentType": item.document_type,
                    "matchMethod": item.match_method,
                    "image": item.image,
                    "pdf": item.pdf,
                }
                for item in result.evidences[:5]
            ]
            await context.publish(
                "retrieval_completed",
                title="知识库检索完成" if result.ok else "知识库检索失败",
                description=(
                    f"检索完成，共获得 {len(result.evidences)} 条候选证据。"
                    if result.ok
                    else "检索服务调用失败，请根据错误代码检查后端状态。"
                ),
                data={
                    "ok": result.ok,
                    "query": result.query,
                    "evidenceCount": len(result.evidences),
                    "sufficient": result.sufficient,
                    "warnings": result.warnings,
                    "evidences": public_evidences,
                    "errorCode": result.error_code,
                    "errorMessage": result.error_message,
                },
            )
        return payload

    async def aclose(self) -> None:
        await self.backend.aclose()


class ValidateCodeResultTool(Tool):
    name = "validate_code_result"
    description = (
        "校验编码分析结果的字符规范、状态一致性和资料证据来源。"
        "编码纠错或生成完成后、向用户输出前必须调用。"
    )

    def __init__(self, evidence_store: EvidenceStore) -> None:
        self.evidence_store = evidence_store
        self.parameters = {
            "type": "object",
            "properties": {
                "original_code": {"type": "string", "minLength": 1, "maxLength": 200},
                "normalized_code": {"type": "string", "minLength": 1, "maxLength": 200},
                "corrected_code": {"type": "string", "minLength": 1, "maxLength": 200},
                "status": {
                    "type": "string",
                    "enum": ["unchanged", "corrected", "needs_review"],
                },
                "confidence": {
                    "type": "string",
                    "enum": ["high", "medium", "low"],
                },
                "changes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "original": {"type": "string"},
                            "corrected": {"type": "string"},
                            "rule": {"type": "string"},
                            "source": {
                                "type": "string",
                                "enum": ["fixed_symbol", "document_rule"],
                            },
                            "evidence_ids": {
                                "type": "array",
                                "items": {"type": "string"},
                                "default": [],
                            },
                        },
                        "required": ["original", "corrected", "rule", "source"],
                        "additionalProperties": False,
                    },
                    "default": [],
                },
            },
            "required": [
                "original_code",
                "normalized_code",
                "corrected_code",
                "status",
                "confidence",
                "changes",
            ],
            "additionalProperties": False,
        }

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return {"material-code-correction"}

    async def execute(
        self,
        original_code: str,
        normalized_code: str,
        corrected_code: str,
        status: Literal["unchanged", "corrected", "needs_review"],
        confidence: Literal["high", "medium", "low"],
        changes: list[dict[str, Any]],
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        issues: list[str] = []
        expected_normalized, expected_fixed_changes = normalize_fixed_symbols(original_code)
        if normalized_code != expected_normalized:
            issues.append("normalized_code 与固定字符规则结果不一致")
        canonical_corrected, _ = normalize_fixed_symbols(corrected_code)
        if corrected_code != canonical_corrected:
            issues.append("corrected_code 仍包含未规范化的固定字符")

        unknown_sources = [
            str(item.get("source"))
            for item in changes
            if item.get("source") not in {"fixed_symbol", "document_rule"}
        ]
        if unknown_sources:
            issues.append(f"存在不支持的修改来源：{', '.join(sorted(set(unknown_sources)))}")
        fixed_changes = [item for item in changes if item.get("source") == "fixed_symbol"]
        supplied_fixed = [
            {
                "original": str(item.get("original", "")),
                "corrected": str(item.get("corrected", "")),
                "rule": str(item.get("rule", "")),
                "source": "fixed_symbol",
            }
            for item in fixed_changes
        ]
        if supplied_fixed != expected_fixed_changes:
            issues.append("fixed_symbol 修改明细与确定性规范化结果不一致")
        document_changes = [item for item in changes if item.get("source") == "document_rule"]
        evidence_ids = [
            str(evidence_id)
            for item in document_changes
            for evidence_id in item.get("evidence_ids", [])
        ]
        if document_changes and context is None:
            issues.append("缺少会话上下文，无法核验文档证据")
        elif document_changes:
            missing = await self.evidence_store.missing(context.session_id, evidence_ids)
            if missing:
                issues.append(f"引用了当前会话未检索到的证据：{', '.join(sorted(set(missing)))}")
            for item in document_changes:
                if not item.get("evidence_ids"):
                    issues.append("document_rule 修改缺少 evidence_ids")

        if corrected_code != normalized_code and not document_changes:
            issues.append("结构性编码修改缺少 document_rule 证据")
        if status == "unchanged" and corrected_code != original_code:
            issues.append("状态为 unchanged，但编码已经发生变化")
        if status == "unchanged" and changes:
            issues.append("状态为 unchanged，但包含修改明细")
        if status == "corrected" and corrected_code == original_code:
            issues.append("状态为 corrected，但编码没有变化")
        if status == "corrected" and not changes:
            issues.append("状态为 corrected，但没有修改明细")
        if status == "needs_review" and confidence == "high":
            issues.append("needs_review 不能使用 high 置信度")

        valid = not issues
        payload = {
            "ok": True,
            "valid": valid,
            "safe_to_use": valid and status in {"unchanged", "corrected"},
            "status": status if valid else "needs_review",
            "confidence": confidence if valid else "low",
            "issues": issues,
        }
        if context is not None:
            await context.publish(
                "validation_completed",
                title="纠错结果校验完成",
                description=(
                    "纠错结果已通过确定性规则和会话证据校验。"
                    if payload["safe_to_use"]
                    else "纠错结果尚不能作为正式编码使用，需要检查校验问题或人工复核。"
                ),
                data={
                    "valid": payload["valid"],
                    "safeToUse": payload["safe_to_use"],
                    "status": payload["status"],
                    "confidence": payload["confidence"],
                    "issues": payload["issues"],
                    "originalCode": original_code,
                    "normalizedCode": normalized_code,
                    "correctedCode": corrected_code,
                },
            )
        return payload


class ValidateCodeGenerationResultTool(Tool):
    name = "validate_code_generation_result"
    description = (
        "校验按参数生成/推荐物料编码的结果是否具备必要参数、资料证据和一致的状态。"
        "编码生成或候选推荐完成后、向用户输出前调用。"
    )

    def __init__(self, evidence_store: EvidenceStore) -> None:
        self.evidence_store = evidence_store
        self.parameters = {
            "type": "object",
            "properties": {
                "generated_code": {
                    "type": "string",
                    "description": "生成或推荐的规格代号；无法生成时传空字符串",
                    "default": "",
                    "maxLength": 300,
                },
                "status": {
                    "type": "string",
                    "enum": ["success", "candidate", "failed"],
                    "description": "success=可明确生成，candidate=只能给候选，failed=无法生成",
                },
                "user_parameters": {
                    "type": "object",
                    "description": "已采用的用户参数，例如系列、缸径、行程、安装方式等",
                    "default": {},
                },
                "missing_parameters": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "缺失且会影响编码的关键参数",
                    "default": [],
                },
                "conflicts": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "参数冲突、超出资料规则或无法确认的事项",
                    "default": [],
                },
                "evidence_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "支撑生成结论的 evidenceId，必须来自本轮 query_code/search_material_docs 返回",
                    "default": [],
                },
                "explanation": {
                    "type": "string",
                    "description": "生成、候选或失败的简短依据",
                    "default": "",
                    "maxLength": 2000,
                },
            },
            "required": ["generated_code", "status", "user_parameters", "evidence_ids"],
            "additionalProperties": False,
        }

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return {"material-code-generation"}

    async def execute(
        self,
        generated_code: str = "",
        status: Literal["success", "candidate", "failed"] = "failed",
        user_parameters: dict[str, Any] | None = None,
        missing_parameters: list[str] | None = None,
        conflicts: list[str] | None = None,
        evidence_ids: list[str] | None = None,
        explanation: str = "",
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        code = str(generated_code or "").strip()
        params = user_parameters if isinstance(user_parameters, dict) else {}
        missing = [str(item).strip() for item in missing_parameters or [] if str(item).strip()]
        conflict_items = [str(item).strip() for item in conflicts or [] if str(item).strip()]
        evidence = [str(item).strip() for item in evidence_ids or [] if str(item).strip()]
        issues: list[str] = []

        if status not in {"success", "candidate", "failed"}:
            issues.append("status 必须是 success、candidate 或 failed")
            status = "failed"
        if status in {"success", "candidate"} and not code:
            issues.append("成功或候选状态必须提供 generated_code")
        if status == "success" and missing:
            issues.append("存在缺失关键参数时不能标记为 success")
        if status == "success" and conflict_items:
            issues.append("存在参数冲突或资料不确定项时不能标记为 success")
        if status in {"success", "candidate"} and not evidence:
            issues.append("生成或候选编码必须引用至少一个本轮检索 evidenceId")
        if status == "failed" and code:
            issues.append("failed 状态不应返回确定 generated_code")
        if status == "failed" and not (missing or conflict_items or str(explanation).strip()):
            issues.append("failed 状态必须说明缺失参数、冲突或失败原因")
        if code and ("\n" in code or "\r" in code):
            issues.append("generated_code 只能填写编码本身，不能包含换行或说明文字")
        if status in {"success", "candidate"} and not params:
            issues.append("生成或候选编码必须列出已采用的用户参数")

        missing_evidence: list[str] = []
        if context is not None and evidence:
            missing_evidence = await self.evidence_store.missing(context.session_id, evidence)
            if missing_evidence:
                issues.append(f"引用了当前会话未检索到的证据：{', '.join(missing_evidence)}")

        valid = not issues
        safe_to_use = valid and status == "success"
        payload = {
            "ok": True,
            "valid": valid,
            "safe_to_use": safe_to_use,
            "status": "success" if safe_to_use else "needs_review",
            "generation_status": status,
            "generated_code": code,
            "user_parameters": params,
            "missing_parameters": missing,
            "conflicts": conflict_items,
            "evidence_ids": evidence,
            "missing_evidence_ids": missing_evidence,
            "issues": issues,
            "explanation": str(explanation or "").strip(),
        }
        if context is not None:
            await context.publish(
                "code_generation_validation_completed",
                title="编码生成结果校验完成",
                description=(
                    "编码生成结果已通过校验。"
                    if safe_to_use
                    else "编码生成结果需要人工复核或补充参数。"
                ),
                data={
                    "valid": valid,
                    "safeToUse": safe_to_use,
                    "generationStatus": status,
                    "issueCount": len(issues),
                    "missingEvidenceCount": len(missing_evidence),
                },
            )
        return payload


def build_retrieval_backend(settings: Settings) -> RetrievalBackend:
    if settings.material_tool_backend == "local":
        return LocalRetrievalBackend(settings)
    return HttpRetrievalBackend(settings)
