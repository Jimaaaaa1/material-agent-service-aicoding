from __future__ import annotations

import json
from typing import Any

import httpx

from material_agent.config import Settings
from material_agent.tools.base import Tool, ToolContext


def _as_text(value: Any) -> str:
    return str(value or "").strip()


def _as_float(value: Any) -> float | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _first_present(item: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    return None


def _normalize_inventory_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "material_code": _as_text(_first_present(item, "物料编码", "material_code")),
        "material_name": _as_text(_first_present(item, "物料名称", "material_name")),
        "spec_model": _as_text(_first_present(item, "规格型号", "spec_model")),
        "warehouse_name": _as_text(_first_present(item, "仓库名称", "warehouse_name")),
        "basic_unit_stock": _as_float(
            _first_present(item, "基本单位库存量", "basic_unit_stock")
        ),
        "available_quantity": _as_float(_first_present(item, "可用数量", "available_quantity")),
        "inventory_status": _as_text(_first_present(item, "库存状态", "inventory_status")),
        "inventory_age_days": _as_int(_first_present(item, "库龄", "inventory_age_days")),
        "raw": item,
    }


def _summarize_inventory(items: list[dict[str, Any]]) -> dict[str, Any]:
    stock_total = sum(
        item["basic_unit_stock"] for item in items if item.get("basic_unit_stock") is not None
    )
    available_total = sum(
        item["available_quantity"] for item in items if item.get("available_quantity") is not None
    )
    warehouses = sorted(
        {
            str(item.get("warehouse_name") or "").strip()
            for item in items
            if str(item.get("warehouse_name") or "").strip()
        }
    )
    statuses = sorted(
        {
            str(item.get("inventory_status") or "").strip()
            for item in items
            if str(item.get("inventory_status") or "").strip()
        }
    )
    return {
        "match_count": len(items),
        "stock_total": stock_total,
        "available_total": available_total,
        "warehouses": warehouses,
        "inventory_statuses": statuses,
    }


def _parse_inventory_payload(payload: Any, *, model: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "model": model,
            "error_code": "erp_inventory_invalid_response",
            "error_message": "ERP 库存 API JSON 顶层必须是对象",
        }
    success = payload.get("success")
    code = payload.get("code")
    if success is False or (code is not None and code != 200):
        return {
            "ok": False,
            "model": model,
            "error_code": "erp_inventory_api_error",
            "error_message": _as_text(payload.get("message")) or "ERP 库存 API 返回失败状态",
            "raw_status": {"success": success, "code": code},
        }
    raw_items = payload.get("result") or []
    if not isinstance(raw_items, list):
        raw_items = []
    items = [
        _normalize_inventory_item(item)
        for item in raw_items
        if isinstance(item, dict)
    ]
    return {
        "ok": True,
        "model": model,
        "match_count": len(items),
        "summary": _summarize_inventory(items),
        "items": items,
        "timestamp": payload.get("timestamp"),
        "warnings": [] if items else ["ERP 库存查询未返回匹配记录"],
    }


class ErpInventoryBackend:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        timeout = httpx.Timeout(
            timeout=settings.erp_inventory_timeout,
            connect=settings.erp_inventory_connect_timeout,
        )
        transport = httpx.AsyncHTTPTransport(retries=settings.erp_inventory_retries)
        self.client = httpx.AsyncClient(timeout=timeout, transport=transport)
        self._closed = False

    async def query(self, *, model: str, limit: int) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        try:
            response = await self.client.post(
                self.settings.erp_inventory_endpoint,
                headers=headers,
                json={"model": model, "limit": limit},
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            return {
                "ok": False,
                "model": model,
                "error_code": "erp_inventory_http_status",
                "error_message": f"ERP 库存 API 返回 HTTP {exc.response.status_code}",
            }
        except httpx.HTTPError as exc:
            return {
                "ok": False,
                "model": model,
                "error_code": "erp_inventory_unavailable",
                "error_message": f"无法访问 ERP 库存 API：{exc}",
            }
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return {
                "ok": False,
                "model": model,
                "error_code": "erp_inventory_invalid_response",
                "error_message": f"ERP 库存 API 返回格式无效：{exc}",
            }
        return _parse_inventory_payload(payload, model=model)

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            await self.client.aclose()


class QueryErpInventoryTool(Tool):
    name = "query_erp_inventory"
    description = (
        "查询 ERP 预览库存。物料解析、编码纠错或编码生成类回答在输出最终结论前必须调用；"
        "文献资料检索类任务不要调用。"
    )

    def __init__(self, backend: ErpInventoryBackend, *, default_limit: int = 2000) -> None:
        self.backend = backend
        self.default_limit = max(1, int(default_limit))
        self.parameters = {
            "type": "object",
            "properties": {
                "model": {
                    "type": "string",
                    "description": "要查询 ERP 库存的完整规格型号、订购码或物料编码",
                    "minLength": 1,
                    "maxLength": 200,
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回记录数",
                    "minimum": 1,
                    "maximum": 5000,
                    "default": self.default_limit,
                },
            },
            "required": ["model"],
            "additionalProperties": False,
        }

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return {
            "material-query",
            "material-code-generation",
            "material-code-correction",
        }

    async def execute(
        self,
        model: str,
        limit: int | None = None,
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        model_text = _as_text(model)
        if not model_text:
            return {
                "ok": False,
                "error_code": "invalid_arguments",
                "error_message": "model 不能为空",
            }
        try:
            resolved_limit = max(1, min(int(limit or self.default_limit), 5000))
        except (TypeError, ValueError):
            return {
                "ok": False,
                "model": model_text,
                "error_code": "invalid_arguments",
                "error_message": "limit 必须是整数",
            }
        result = await self.backend.query(model=model_text, limit=resolved_limit)
        if context is not None:
            await context.publish(
                "erp_inventory_completed",
                title="ERP 库存查询完成" if result.get("ok") else "ERP 库存查询失败",
                description=(
                    f"ERP 库存查询返回 {result.get('match_count', 0)} 条匹配记录。"
                    if result.get("ok")
                    else "ERP 库存服务调用失败，请根据错误代码检查后端。"
                ),
                data={
                    "ok": bool(result.get("ok")),
                    "model": model_text,
                    "matchCount": result.get("match_count", 0),
                    "summary": result.get("summary"),
                    "errorCode": result.get("error_code"),
                },
            )
        return result

    async def aclose(self) -> None:
        await self.backend.aclose()


class QueryErpInventoryBatchTool(Tool):
    name = "query_erp_inventory_batch"
    description = "批量查询 BOM 或多物料任务中的 ERP 预览库存，避免逐个物料循环调用单型号库存工具。"

    def __init__(
        self,
        backend: ErpInventoryBackend,
        *,
        default_limit: int = 2000,
        max_batch_size: int = 20,
    ) -> None:
        self.backend = backend
        self.default_limit = max(1, int(default_limit))
        self.max_batch_size = max(1, int(max_batch_size))
        self.parameters = {
            "type": "object",
            "properties": {
                "models": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 200},
                    "minItems": 1,
                    "maxItems": self.max_batch_size,
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5000,
                    "default": self.default_limit,
                },
            },
            "required": ["models"],
            "additionalProperties": False,
        }

    def required_skills(self, arguments: dict[str, Any]) -> set[str]:
        del arguments
        return {"material-bom-review"}

    async def execute(
        self,
        models: list[str],
        limit: int | None = None,
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        try:
            resolved_limit = max(1, min(int(limit or self.default_limit), 5000))
        except (TypeError, ValueError):
            return {
                "ok": False,
                "error_code": "invalid_arguments",
                "error_message": "limit 必须是整数",
            }
        unique_models: list[str] = []
        seen: set[str] = set()
        for model in models:
            value = _as_text(model)
            if value and value not in seen:
                seen.add(value)
                unique_models.append(value)
            if len(unique_models) >= self.max_batch_size:
                break
        if context is not None:
            await context.publish(
                "erp_inventory_batch_started",
                title="ERP 库存批量查询开始",
                description=f"正在批量查询 {len(unique_models)} 个唯一型号或编码。",
                data={"modelCount": len(unique_models)},
            )
        items = []
        for model in unique_models:
            items.append(await self.backend.query(model=model, limit=resolved_limit))
        payload = {
            "ok": True,
            "requested_count": len(models),
            "queried_count": len(unique_models),
            "success_count": sum(1 for item in items if item.get("ok")),
            "items": items,
            "warnings": (
                []
                if len(unique_models) == len([model for model in models if _as_text(model)])
                else ["ERP 批量查询已按最大数量或重复型号截断"]
            ),
        }
        if context is not None:
            await context.publish(
                "erp_inventory_batch_completed",
                title="ERP 库存批量查询完成",
                description=(
                    f"ERP 批量查询完成，成功 {payload['success_count']} / {len(unique_models)}。"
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


def build_erp_inventory_backend(settings: Settings) -> ErpInventoryBackend:
    return ErpInventoryBackend(settings)
