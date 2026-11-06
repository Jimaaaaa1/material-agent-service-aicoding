import asyncio

from material_agent.config import Settings
from material_agent.tools.erp import (
    QueryErpInventoryBatchTool,
    QueryErpInventoryTool,
    _parse_inventory_payload,
)
from material_agent.tools.base import ToolContext


ERP_SAMPLE = {
    "success": True,
    "message": "操作成功！",
    "code": 200,
    "result": [
        {
            "物料编码": "2.02.C026323-0000",
            "物料名称": "气缸",
            "规格型号": "亚德客，ACQJ32*50-10S",
            "仓库名称": "采购零部件仓库",
            "基本单位库存量": 7.0,
            "可用数量": 0.0,
            "库存状态": "可用",
            "库龄": 20,
        }
    ],
    "timestamp": 1788231899925,
}


class FakeErpBackend:
    def __init__(self):
        self.calls = []
        self.closed = False

    async def query(self, *, model, limit):
        self.calls.append((model, limit))
        return _parse_inventory_payload(ERP_SAMPLE, model=model)

    async def aclose(self):
        self.closed = True


def test_parse_inventory_payload_preserves_zero_available_quantity():
    result = _parse_inventory_payload(ERP_SAMPLE, model="ACQJ32*50-10S")

    assert result["ok"] is True
    assert result["match_count"] == 1
    assert result["summary"]["stock_total"] == 7.0
    assert result["summary"]["available_total"] == 0.0
    assert result["items"][0]["material_code"] == "2.02.C026323-0000"
    assert result["items"][0]["available_quantity"] == 0.0
    assert result["items"][0]["inventory_age_days"] == 20


def test_query_erp_inventory_tool_uses_default_limit_and_publishes_event():
    backend = FakeErpBackend()
    tool = QueryErpInventoryTool(backend, default_limit=2000)
    events = []

    async def publish(event):
        events.append(event)

    async def scenario():
        return await tool.execute(
            "ACQJ32*50-10S",
            context=ToolContext(session_id="session-a", publish_event=publish),
        )

    result = asyncio.run(scenario())

    assert result["ok"] is True
    assert backend.calls == [("ACQJ32*50-10S", 2000)]
    assert events[0]["type"] == "erp_inventory_completed"
    assert events[0]["data"]["summary"]["available_total"] == 0.0


def test_query_erp_inventory_batch_dedupes_and_limits_models():
    backend = FakeErpBackend()
    tool = QueryErpInventoryBatchTool(backend, default_limit=100, max_batch_size=2)

    result = asyncio.run(
        tool.execute(["ACQJ32*50-10S", "ACQJ32*50-10S", "SE32Ax160S"])
    )

    assert result["ok"] is True
    assert result["queried_count"] == 2
    assert backend.calls == [("ACQJ32*50-10S", 100), ("SE32Ax160S", 100)]


def test_settings_include_erp_inventory_defaults():
    settings = Settings(_env_file=None, agent_deployment_mode="local")

    assert settings.erp_inventory_endpoint.endswith("/lak/open/tanaka/previewInventory")
    assert settings.erp_inventory_default_limit == 2000
