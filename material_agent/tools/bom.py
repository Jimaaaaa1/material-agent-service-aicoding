from __future__ import annotations

import re
from typing import Any, Literal

from material_agent.schemas import MaterialToolResult
from material_agent.tools.base import Tool, ToolContext
from material_agent.tools.evidence import normalize_fixed_symbols
from material_agent.tools.material import MaterialBackend, _backend_reference_limit


_MATERIAL_CODE_PATTERN = re.compile(
    r"\b\d+(?:\.\d+)+\.[A-Za-z]\d+(?:[-_/][A-Za-z0-9]+)*\b"
)

_HEADER_ALIASES = {
    "父项物料编码": "parent_code",
    "父项编码": "parent_code",
    "物料编码": "parent_code",
    "父项物料名称": "parent_name",
    "物料名称": "parent_name",
    "规格型号": "parent_spec",
    "数据状态": "data_status",
    "禁用状态": "disabled_status",
    "项次": "line_no",
    "子项物料编码": "child_code",
    "子项编码": "child_code",
    "子项物料名称": "child_name",
    "子项名称": "child_name",
    "子项基本单位": "base_unit",
    "子项规格型号": "child_spec",
    "子项单位": "unit",
    "用量:分子": "quantity",
    "用量": "quantity",
}


def _as_text(value: Any) -> str:
    return str(value or "").strip()


def _split_line(line: str) -> list[str]:
    if "\t" in line:
        return [item.strip() for item in line.split("\t")]
    return [item.strip() for item in re.split(r"\s{2,}", line.strip()) if item.strip()]


def _find_header(lines: list[str]) -> tuple[int, list[str]] | None:
    for index, line in enumerate(lines):
        cells = _split_line(line)
        if len(cells) >= 3 and any(cell in _HEADER_ALIASES for cell in cells):
            return index, cells
    return None


def _mapped_rows(lines: list[str], max_rows: int) -> list[dict[str, Any]]:
    header = _find_header(lines)
    if header is None:
        return []
    header_index, header_cells = header
    fields = [_HEADER_ALIASES.get(cell, cell) for cell in header_cells]
    rows: list[dict[str, Any]] = []
    for source_index, line in enumerate(lines[header_index + 1 :], start=header_index + 2):
        cells = _split_line(line)
        if len(cells) < 2:
            continue
        item = {
            "row_index": len(rows) + 1,
            "source_line": source_index,
            "raw": line[:1000],
        }
        for field, value in zip(fields, cells):
            if field in {
                "parent_code",
                "parent_name",
                "parent_spec",
                "data_status",
                "disabled_status",
                "line_no",
                "child_code",
                "child_name",
                "base_unit",
                "child_spec",
                "unit",
                "quantity",
            }:
                item[field] = value
        if item.get("child_code") or item.get("parent_code"):
            rows.append(item)
        if len(rows) >= max_rows:
            break
    return rows


def _fallback_code_rows(text: str, max_rows: int) -> list[dict[str, Any]]:
    codes = []
    seen = set()
    for match in _MATERIAL_CODE_PATTERN.finditer(text):
        code = match.group(0)
        if code in seen:
            continue
        seen.add(code)
        codes.append(code)
        if len(codes) >= max_rows + 1:
            break
    if not codes:
        return []
    parent_code = codes[0] if len(codes) > 1 else ""
    child_codes = codes[1:] if len(codes) > 1 else codes
    return [
        {
            "row_index": index,
            "parent_code": parent_code,
            "child_code": code,
            "raw": code,
            "parse_method": "code_extraction",
        }
        for index, code in enumerate(child_codes[:max_rows], start=1)
    ]


def _unique_codes(rows: list[dict[str, Any]]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for field in ("parent_code", "child_code"):
            code = _as_text(row.get(field))
            if code and code not in seen:
                seen.add(code)
                result.append(code)
    return result


def _quantity(value: Any) -> float | None:
    text = _as_text(value)
    if not text:
        return None
    try:
        return float(text.replace(",", ""))
    except ValueError:
        return None


class ParseBomTableTool(Tool):
    name = "parse_bom_table"
    description = "解析前端传入的 BOM 表格文本，提取父项、子项、单位、用量和状态字段。"
    parameters = {
        "type": "object",
        "properties": {
            "bom_text": {
                "type": "string",
                "description": "用户上传或粘贴的 BOM 表格文本",
                "minLength": 1,
                "maxLength": 50000,
            },
            "max_rows": {
                "type": "integer",
                "minimum": 1,
                "maximum": 200,
                "default": 100,
            },
        },
        "required": ["bom_text"],
        "additionalProperties": False,
    }

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return {"material-bom-review"}

    async def execute(
        self,
        bom_text: str,
        max_rows: int = 100,
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        try:
            max_rows = max(1, min(int(max_rows), 200))
        except (TypeError, ValueError):
            return {
                "ok": False,
                "error_code": "invalid_arguments",
                "error_message": "max_rows 必须是整数",
            }
        text = _as_text(bom_text)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        rows = _mapped_rows(lines, max_rows)
        parse_method = "header_mapping" if rows else "code_extraction"
        if not rows:
            rows = _fallback_code_rows(text, max_rows)
        payload = {
            "ok": bool(rows),
            "parse_method": parse_method,
            "row_count": len(rows),
            "rows": rows,
            "codes": _unique_codes(rows),
            "warnings": [] if rows else ["未能从 BOM 文本中提取物料编码或结构化行"],
        }
        if context is not None:
            await context.publish(
                "bom_parsed",
                title="BOM 解析完成" if rows else "BOM 解析未获得有效行",
                description=f"已解析 {len(rows)} 行 BOM 数据，解析方式为 {parse_method}。",
                data={
                    "rowCount": len(rows),
                    "parseMethod": parse_method,
                    "codeCount": len(payload["codes"]),
                    "warnings": payload["warnings"],
                },
            )
        return payload


class ValidateBomBasicsTool(Tool):
    name = "validate_bom_basics"
    description = "对 BOM 行做本地确定性校验：必填字段、重复子项、用量、状态和父子项关系。"
    parameters = {
        "type": "object",
        "properties": {
            "rows": {
                "type": "array",
                "description": "parse_bom_table 返回的 rows",
                "items": {"type": "object"},
                "maxItems": 200,
            }
        },
        "required": ["rows"],
        "additionalProperties": False,
    }

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return {"material-bom-review"}

    async def execute(
        self,
        rows: list[dict[str, Any]],
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        issues: list[dict[str, Any]] = []
        if not rows:
            issues.append(
                {
                    "severity": "high",
                    "row_index": None,
                    "field": "rows",
                    "message": "BOM 未解析出有效行",
                    "recommendation": "请检查上传文件是否包含父项和子项物料编码",
                }
            )
        seen_child: dict[str, int] = {}
        for index, row in enumerate(rows, start=1):
            row_index = row.get("row_index", index)
            parent_code = _as_text(row.get("parent_code"))
            child_code = _as_text(row.get("child_code"))
            if not parent_code:
                issues.append(
                    {
                        "severity": "medium",
                        "row_index": row_index,
                        "field": "parent_code",
                        "message": "缺少父项物料编码",
                        "recommendation": "补充父项编码后再审批父子关系",
                    }
                )
            if not child_code:
                issues.append(
                    {
                        "severity": "high",
                        "row_index": row_index,
                        "field": "child_code",
                        "message": "缺少子项物料编码",
                        "recommendation": "补充子项编码或删除空行",
                    }
                )
                continue
            if parent_code and parent_code == child_code:
                issues.append(
                    {
                        "severity": "high",
                        "row_index": row_index,
                        "field": "child_code",
                        "message": "子项编码与父项编码相同",
                        "recommendation": "检查 BOM 层级或替换为正确子项",
                    }
                )
            first_seen = seen_child.get(child_code)
            if first_seen is not None:
                issues.append(
                    {
                        "severity": "medium",
                        "row_index": row_index,
                        "field": "child_code",
                        "message": f"子项编码重复，首次出现在第 {first_seen} 行",
                        "recommendation": "确认是否需要合并用量或保留为不同工序项",
                    }
                )
            else:
                seen_child[child_code] = int(row_index)
            quantity = _quantity(row.get("quantity"))
            if row.get("quantity") not in {None, ""} and quantity is None:
                issues.append(
                    {
                        "severity": "medium",
                        "row_index": row_index,
                        "field": "quantity",
                        "message": "用量不是有效数字",
                        "recommendation": "修正用量格式",
                    }
                )
            elif quantity is not None and quantity <= 0:
                issues.append(
                    {
                        "severity": "high",
                        "row_index": row_index,
                        "field": "quantity",
                        "message": "用量必须大于 0",
                        "recommendation": "删除无效子项或填写正确用量",
                    }
                )
            disabled = _as_text(row.get("disabled_status"))
            if disabled and disabled not in {"未禁用", "否", "N", "0", "正常"}:
                issues.append(
                    {
                        "severity": "high",
                        "row_index": row_index,
                        "field": "disabled_status",
                        "message": f"子项或行状态为禁用：{disabled}",
                        "recommendation": "禁用物料不能直接审批通过",
                    }
                )
            data_status = _as_text(row.get("data_status"))
            if data_status and data_status not in {"已审核", "审核", "正常", "有效", "启用"}:
                issues.append(
                    {
                        "severity": "medium",
                        "row_index": row_index,
                        "field": "data_status",
                        "message": f"数据状态需要复核：{data_status}",
                        "recommendation": "确认该物料数据状态是否允许用于 BOM",
                    }
                )
        high = sum(1 for item in issues if item["severity"] == "high")
        medium = sum(1 for item in issues if item["severity"] == "medium")
        result_type = "reject" if high else "needs_review" if medium else "pass"
        payload = {
            "ok": True,
            "result_type": result_type,
            "row_count": len(rows),
            "issue_count": len(issues),
            "issues": issues,
        }
        if context is not None:
            await context.publish(
                "bom_validation_completed",
                title="BOM 基础校验完成",
                description=f"基础校验发现 {len(issues)} 个问题，结论为 {result_type}。",
                data={
                    "rowCount": len(rows),
                    "issueCount": len(issues),
                    "resultType": result_type,
                },
            )
        return payload


class NormalizeMaterialCodesBatchTool(Tool):
    name = "normalize_material_codes_batch"
    description = "批量执行物料编码固定字符规范化，避免 BOM 每行单独调用规范化工具。"
    parameters = {
        "type": "object",
        "properties": {
            "codes": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 200},
                "minItems": 1,
                "maxItems": 200,
            }
        },
        "required": ["codes"],
        "additionalProperties": False,
    }

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return {"material-bom-review", "material-code-correction"}

    async def execute(
        self,
        codes: list[str],
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for code in codes[:200]:
            original = _as_text(code)
            if not original or original in seen:
                continue
            seen.add(original)
            normalized, changes = normalize_fixed_symbols(original)
            suspicious = []
            for position, char in enumerate(normalized):
                if char.isalnum() or char in "-_/×+.,，、=φⅠⅡⅢ ":
                    continue
                suspicious.append(
                    {
                        "character": char,
                        "position": position,
                        "reason": "字符不在固定规范字符集合中，需要结合资料判断",
                    }
                )
            items.append(
                {
                    "original_code": original,
                    "normalized_code": normalized,
                    "changed": normalized != original,
                    "changes": changes,
                    "suspicious_characters": suspicious,
                }
            )
        payload = {
            "ok": True,
            "code_count": len(items),
            "changed_count": sum(1 for item in items if item["changed"]),
            "suspicious_count": sum(
                len(item["suspicious_characters"]) for item in items
            ),
            "items": items,
        }
        if context is not None:
            await context.publish(
                "bom_codes_normalized",
                title="BOM 编码批量规范化完成",
                description=(
                    f"已规范化 {len(items)} 个唯一编码，"
                    f"其中 {payload['changed_count']} 个发生固定字符变化。"
                ),
                data={
                    "codeCount": payload["code_count"],
                    "changedCount": payload["changed_count"],
                    "suspiciousCount": payload["suspicious_count"],
                },
            )
        return payload


class QueryMaterialBatchTool(Tool):
    name = "query_material_batch"
    description = "批量查询 BOM 中多个物料编码的资料摘要，避免每个编码占用一次 Agent 工具调用。"

    def __init__(self, backend: MaterialBackend, *, max_batch_size: int = 20) -> None:
        self.backend = backend
        self.max_batch_size = max(1, int(max_batch_size))
        self.parameters = {
            "type": "object",
            "properties": {
                "codes": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 200},
                    "minItems": 1,
                    "maxItems": self.max_batch_size,
                },
                "question_template": {
                    "type": "string",
                    "description": "可选查询模板，使用 {code} 代表物料编码",
                    "default": "查询物料编码 {code} 的名称、规格型号、单位、状态和关键参数",
                },
            },
            "required": ["codes"],
            "additionalProperties": False,
        }

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return {"material-bom-review"}

    async def execute(
        self,
        codes: list[str],
        question_template: str = "查询物料编码 {code} 的名称、规格型号、单位、状态和关键参数",
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        reference_limit = _backend_reference_limit(self.backend)
        unique_codes: list[str] = []
        seen: set[str] = set()
        for code in codes:
            value = _as_text(code)
            if value and value not in seen:
                seen.add(value)
                unique_codes.append(value)
            if len(unique_codes) >= self.max_batch_size:
                break
        if context is not None:
            await context.publish(
                "bom_material_query_started",
                title="BOM 物料批量查询开始",
                description=f"正在批量查询 {len(unique_codes)} 个唯一物料编码。",
                data={"codeCount": len(unique_codes)},
            )
        results: list[dict[str, Any]] = []
        collected_evidences: list[dict[str, Any]] = []
        for code in unique_codes:
            question = str(question_template or "").replace("{code}", code)
            if not question.strip():
                question = f"查询物料编码 {code} 的名称、规格型号、单位、状态和关键参数"
            result: MaterialToolResult = await self.backend.query(
                question=question,
                operation="query_material",
            )
            raw = result.raw if isinstance(result.raw, dict) else {}
            evidences = raw.get("evidences") if isinstance(raw.get("evidences"), list) else []
            evidence_items = []
            for evidence in evidences[:reference_limit]:
                if not isinstance(evidence, dict):
                    continue
                evidence_item = {
                    "code": code,
                    "evidence_id": evidence.get("evidence_id"),
                    "source": evidence.get("source"),
                    "page": evidence.get("page"),
                    "relevance": evidence.get("relevance", 0),
                    "document_type": evidence.get("document_type"),
                    "pdf": evidence.get("pdf"),
                    "content": str(evidence.get("content") or "")[:800],
                }
                evidence_items.append(evidence_item)
                if len(collected_evidences) < reference_limit:
                    collected_evidences.append(evidence_item)
            references = []
            for reference in result.references[:reference_limit]:
                item = reference.model_dump(exclude_none=True)
                item.pop("image", None)
                references.append(item)
            results.append(
                {
                    "code": code,
                    "ok": result.ok,
                    "answer_preview": result.answer[:800],
                    "reference_count": len(references),
                    "references": references,
                    "evidences": evidence_items,
                    "error_code": result.error_code,
                    "error_message": result.error_message,
                }
            )
        payload = {
            "ok": True,
            "requested_count": len(codes),
            "queried_count": len(unique_codes),
            "success_count": sum(1 for item in results if item["ok"]),
            "items": results,
            "evidences": collected_evidences,
            "warnings": (
                []
                if len(unique_codes) == len([code for code in codes if _as_text(code)])
                else ["批量查询已按最大数量或重复编码截断"]
            ),
        }
        if context is not None:
            await context.publish(
                "bom_material_query_completed",
                title="BOM 物料批量查询完成",
                description=(
                    f"批量查询完成，成功 {payload['success_count']} / {len(unique_codes)}。"
                ),
                data={
                    "queriedCount": payload["queried_count"],
                    "successCount": payload["success_count"],
                    "warnings": payload["warnings"],
                },
            )
        return payload

    async def aclose(self) -> None:
        await self.backend.aclose()


class ReviewBomRulesTool(Tool):
    name = "review_bom_rules"
    description = "汇总 BOM 基础校验、编码规范化和物料查询结果，生成结构化审批风险结论。"
    parameters = {
        "type": "object",
        "properties": {
            "basic_issues": {
                "type": "array",
                "items": {"type": "object"},
                "default": [],
            },
            "normalized_items": {
                "type": "array",
                "items": {"type": "object"},
                "default": [],
            },
            "material_items": {
                "type": "array",
                "items": {"type": "object"},
                "default": [],
            },
        },
        "required": ["basic_issues", "normalized_items", "material_items"],
        "additionalProperties": False,
    }

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return {"material-bom-review"}

    async def execute(
        self,
        basic_issues: list[dict[str, Any]],
        normalized_items: list[dict[str, Any]],
        material_items: list[dict[str, Any]],
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        risks: list[dict[str, Any]] = []
        risks.extend(basic_issues or [])
        for item in normalized_items or []:
            code = _as_text(item.get("original_code"))
            if item.get("changed"):
                risks.append(
                    {
                        "severity": "low",
                        "code": code,
                        "field": "material_code",
                        "message": f"编码固定字符可规范化为 {item.get('normalized_code')}",
                        "recommendation": "按规范化结果更新展示或继续人工确认",
                    }
                )
            if item.get("suspicious_characters"):
                risks.append(
                    {
                        "severity": "medium",
                        "code": code,
                        "field": "material_code",
                        "message": "编码包含需要资料规则确认的可疑字符",
                        "recommendation": "结合型号规则或人工资料确认后审批",
                    }
                )
        for item in material_items or []:
            if not item.get("ok"):
                risks.append(
                    {
                        "severity": "medium",
                        "code": item.get("code"),
                        "field": "material_lookup",
                        "message": "物料资料查询失败或无结果",
                        "recommendation": "补充资料或人工确认该物料是否可用于当前 BOM",
                    }
                )
        high = sum(1 for item in risks if item.get("severity") == "high")
        medium = sum(1 for item in risks if item.get("severity") == "medium")
        low = sum(1 for item in risks if item.get("severity") == "low")
        if high:
            conclusion: Literal["reject", "needs_review", "pass"] = "reject"
        elif medium:
            conclusion = "needs_review"
        else:
            conclusion = "pass"
        payload = {
            "ok": True,
            "conclusion": conclusion,
            "risk_count": len(risks),
            "high_count": high,
            "medium_count": medium,
            "low_count": low,
            "risks": risks,
        }
        if context is not None:
            await context.publish(
                "bom_review_completed",
                title="BOM 审批规则汇总完成",
                description=f"BOM 审批建议为 {conclusion}，共发现 {len(risks)} 个风险项。",
                data={
                    "conclusion": conclusion,
                    "riskCount": len(risks),
                    "highCount": high,
                    "mediumCount": medium,
                    "lowCount": low,
                },
            )
        return payload
