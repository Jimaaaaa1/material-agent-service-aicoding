import asyncio

from material_agent.schemas import MaterialToolResult
from material_agent.tools import (
    NormalizeMaterialCodesBatchTool,
    ParseBomTableTool,
    QueryMaterialBatchTool,
    ReviewBomRulesTool,
    ValidateBomBasicsTool,
)
from material_agent.tools.material import MaterialBackend


class FakeMaterialBackend(MaterialBackend):
    def __init__(self):
        self.questions = []

    async def query(self, *, question, operation, history=None):
        self.questions.append((question, operation))
        return MaterialToolResult(
            ok=True,
            operation=operation,
            answer=f"{question} 查询结果",
        )


def test_parse_bom_table_extracts_codes_from_uploaded_text():
    text = (
        "帮我审批这个BOM\n"
        "父项物料编码 物料名称 子项物料编码 子项物料名称 用量:分子\n"
        "3.01.A223696-0004 搬运运输带右 2.01.B008077-0002 连接件 1\n"
        "3.01.A223696-0004 搬运运输带右 2.01.B008751-0001 托板 2\n"
    )
    result = asyncio.run(ParseBomTableTool().execute(text))
    assert result["ok"] is True
    assert result["row_count"] == 2
    assert result["rows"][0]["parent_code"] == "3.01.A223696-0004"
    assert result["rows"][0]["child_code"] == "2.01.B008077-0002"


def test_validate_bom_basics_detects_duplicates_and_bad_quantity():
    rows = [
        {"row_index": 1, "parent_code": "P-1", "child_code": "C-1", "quantity": "1"},
        {"row_index": 2, "parent_code": "P-1", "child_code": "C-1", "quantity": "0"},
    ]
    result = asyncio.run(ValidateBomBasicsTool().execute(rows))
    assert result["result_type"] == "reject"
    assert any("重复" in item["message"] for item in result["issues"])
    assert any("大于 0" in item["message"] for item in result["issues"])


def test_normalize_material_codes_batch_dedupes_and_reports_changes():
    result = asyncio.run(
        NormalizeMaterialCodesBatchTool().execute(["ＡＣＱ２０＊５０Ｓ", "ＡＣＱ２０＊５０Ｓ"])
    )
    assert result["code_count"] == 1
    assert result["changed_count"] == 1
    assert result["items"][0]["normalized_code"] == "ACQ20*50S"


def test_query_material_batch_uses_one_tool_call_for_many_codes():
    backend = FakeMaterialBackend()
    result = asyncio.run(
        QueryMaterialBatchTool(backend, max_batch_size=2).execute(["C-1", "C-2", "C-3"])
    )
    assert result["queried_count"] == 2
    assert result["success_count"] == 2
    assert [operation for _, operation in backend.questions] == [
        "query_material",
        "query_material",
    ]


def test_review_bom_rules_summarizes_risk_conclusion():
    result = asyncio.run(
        ReviewBomRulesTool().execute(
            basic_issues=[
                {
                    "severity": "medium",
                    "row_index": 2,
                    "message": "数据状态需要复核",
                }
            ],
            normalized_items=[
                {
                    "original_code": "ＡＣＱ２０",
                    "normalized_code": "ACQ20",
                    "changed": True,
                    "suspicious_characters": [],
                }
            ],
            material_items=[{"code": "C-1", "ok": False}],
        )
    )
    assert result["conclusion"] == "needs_review"
    assert result["medium_count"] == 2
    assert result["low_count"] == 1
