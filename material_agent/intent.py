from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal


IntentName = Literal[
    "bom_review",
    "material_query",
    "code_generation",
    "code_correction",
    "doc_search",
    "general",
]


@dataclass(frozen=True)
class IntentDecision:
    name: IntentName
    confidence: float
    skills: list[str] = field(default_factory=list)
    required_tools: list[str] = field(default_factory=list)
    missing_fields: list[str] = field(default_factory=list)
    reason: str = ""
    source: Literal["rule", "model", "fallback"] = "rule"


INTENT_SKILLS: dict[IntentName, list[str]] = {
    "bom_review": ["material-bom-review"],
    "material_query": ["material-query"],
    "code_generation": ["material-code-generation"],
    "code_correction": ["material-code-correction"],
    "doc_search": ["material-doc-search"],
    "general": [],
}

INTENT_REQUIRED_TOOLS: dict[IntentName, list[str]] = {
    "bom_review": [
        "parse_bom_table",
        "validate_bom_basics",
        "normalize_material_codes_batch",
        "query_material_batch",
        "query_erp_inventory_batch",
        "review_bom_rules",
    ],
    "material_query": ["query_material", "query_erp_inventory"],
    "code_generation": ["query_code", "validate_code_generation_result", "query_erp_inventory"],
    "code_correction": [
        "normalize_material_code",
        "search_material_docs",
        "validate_code_result",
        "query_erp_inventory",
    ],
    "doc_search": ["search_material_docs"],
    "general": [],
}

_CODE_LIKE_PATTERN = re.compile(r"[A-Za-z]{2,}[-_/A-Za-z0-9*×xX（）()]{2,}")
_MATERIAL_CODE_PATTERN = re.compile(r"\d+(?:\.\d+)+\.[A-Za-z]\d+[-_/A-Za-z0-9*×xX（）()]*")
_CHINESE_MODEL_PATTERN = re.compile(r"[\u4e00-\u9fff]")

_GREETING_WORDS = (
    "你好",
    "您好",
    "hello",
    "hi",
    "在吗",
    "谢谢",
    "感谢",
)


def classify_intent(message: str) -> IntentDecision:
    """Small deterministic router for obvious material tasks.

    It deliberately stays conservative: ambiguous requests still go through the
    model without auto-loading a business skill.
    """

    text = str(message or "").strip()
    lowered = text.lower()
    has_code_like = bool(_CODE_LIKE_PATTERN.search(text))
    has_material_code = bool(_MATERIAL_CODE_PATTERN.search(text))

    correction_words = (
        "纠错",
        "校验",
        "检查",
        "是否合法",
        "格式",
        "有误",
        "修正",
        "改正",
        "对不对",
        "有没有问题",
        "能不能用",
        "是否正确",
        "规范吗",
    )
    generation_words = (
        "生成",
        "推荐编码",
        "新编码",
        "订购码",
        "选型",
        "根据参数",
        "配一个",
        "帮我选",
        "怎么编",
        "编码怎么写",
    )
    doc_words = (
        "资料",
        "依据",
        "来源",
        "手册",
        "规则",
        "型号表示",
        "页面",
        "页码",
        "出处",
        "从哪里",
        "哪一页",
    )
    query_words = (
        "解析",
        "查询",
        "含义",
        "是什么",
        "参数",
        "尺寸",
        "行程",
        "缸径",
        "功率",
        "什么意思",
        "代表什么",
        "帮我看",
        "看一下",
    )
    bom_review_words = (
        "bom",
        "BOM",
        "审批",
        "审核",
        "审查",
        "复核",
    )

    if not text or any(word == lowered for word in _GREETING_WORDS):
        return _decision("general", 0.95, "message is empty or greeting")

    if any(word in text for word in bom_review_words) and (has_material_code or has_code_like):
        return _decision(
            "bom_review",
            0.9,
            "message asks to review BOM or material codes",
        )
    if any(word in text for word in correction_words):
        return _decision(
            "code_correction",
            0.92 if has_code_like else 0.78,
            "message contains code correction keywords",
        )
    if any(word in text for word in generation_words):
        missing = [] if has_code_like or any(char.isdigit() for char in text) else ["关键技术参数"]
        return _decision(
            "code_generation",
            0.88 if not missing else 0.76,
            "message contains code generation keywords",
            missing_fields=missing,
        )
    if any(word in text for word in doc_words):
        confidence = 0.84
        skills = list(INTENT_SKILLS["doc_search"])
        required_tools = list(INTENT_REQUIRED_TOOLS["doc_search"])
        if has_code_like and any(word in text for word in query_words):
            skills.append("material-query")
            required_tools.append("query_material")
            confidence = 0.88
        return _decision(
            "doc_search",
            confidence,
            "message asks for documents or evidence",
            skills=skills[:2],
            required_tools=required_tools[:2],
        )
    if has_code_like or any(word in text for word in query_words) or "material" in lowered:
        return _decision(
            "material_query",
            0.82 if has_code_like else 0.72,
            "message looks like a material query",
        )
    return _decision(
        "general",
        0.45 if _CHINESE_MODEL_PATTERN.search(text) else 0.65,
        "no obvious material intent",
    )


def should_use_model_router(
    decision: IntentDecision,
    message: str,
    *,
    threshold: float,
) -> bool:
    text = str(message or "").strip()
    if not text:
        return False
    lowered = text.lower()
    if any(word == lowered for word in _GREETING_WORDS):
        return False
    if decision.confidence >= threshold:
        return False
    # Very short non-material messages are usually greetings or capability
    # questions; keep them in the normal Agent loop without an extra model call.
    if len(text) <= 6 and not _CODE_LIKE_PATTERN.search(text):
        return False
    return True


def parse_model_intent(payload: Any, fallback: IntentDecision) -> IntentDecision:
    if not isinstance(payload, dict):
        return fallback
    raw_name = str(payload.get("intent") or payload.get("name") or "").strip()
    if raw_name not in INTENT_SKILLS:
        return fallback
    name = raw_name  # type: ignore[assignment]
    try:
        confidence = float(payload.get("confidence", fallback.confidence))
    except (TypeError, ValueError):
        confidence = fallback.confidence
    confidence = max(0.0, min(1.0, confidence))
    missing = payload.get("missingFields") or payload.get("missing_fields") or []
    if not isinstance(missing, list):
        missing = [missing]
    raw_skills = payload.get("requiredSkills") or payload.get("skills")
    skills = _valid_items(raw_skills, INTENT_SKILLS[name])
    raw_required_tools = payload.get("requiredTools") or payload.get("tools")
    required_tools = _valid_items(raw_required_tools, INTENT_REQUIRED_TOOLS[name])
    if name == "doc_search":
        required_tools = [
            tool_name
            for tool_name in required_tools
            if tool_name == "search_material_docs"
        ] or list(INTENT_REQUIRED_TOOLS[name])
    if (
        name == "code_generation"
        and "query_code" in required_tools
        and "validate_code_generation_result" not in required_tools
    ):
        required_tools.append("validate_code_generation_result")
    for tool_name in INTENT_REQUIRED_TOOLS[name]:
        if tool_name.startswith("query_erp_inventory") and tool_name not in required_tools:
            required_tools.append(tool_name)
    return IntentDecision(
        name=name,
        confidence=confidence,
        skills=skills[:2],
        required_tools=required_tools,
        missing_fields=[str(item) for item in missing if str(item).strip()][:5],
        reason=str(payload.get("reason") or "model router decision")[:300],
        source="model",
    )


def _decision(
    name: IntentName,
    confidence: float,
    reason: str,
    *,
    skills: list[str] | None = None,
    required_tools: list[str] | None = None,
    missing_fields: list[str] | None = None,
    source: Literal["rule", "model", "fallback"] = "rule",
) -> IntentDecision:
    return IntentDecision(
        name=name,
        confidence=confidence,
        skills=list(INTENT_SKILLS[name] if skills is None else skills),
        required_tools=list(
            INTENT_REQUIRED_TOOLS[name] if required_tools is None else required_tools
        ),
        missing_fields=list(missing_fields or []),
        reason=reason,
        source=source,
    )


def _valid_items(value: Any, fallback: list[str]) -> list[str]:
    if not isinstance(value, list):
        return list(fallback)
    allowed = {
        "load_skill",
        "normalize_material_code",
        "search_material_docs",
        "validate_code_result",
        "validate_code_generation_result",
        "query_material",
        "query_code",
        "query_erp_inventory",
        "parse_bom_table",
        "validate_bom_basics",
        "normalize_material_codes_batch",
        "query_material_batch",
        "query_erp_inventory_batch",
        "review_bom_rules",
        "material-bom-review",
        "material-code-correction",
        "material-query",
        "material-code-generation",
        "material-doc-search",
    }
    result = [str(item) for item in value if str(item) in allowed]
    return result or list(fallback)
