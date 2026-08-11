import asyncio

from material_agent.schemas import RetrievalEvidence, RetrievalToolResult
from material_agent.tools import (
    EvidenceStore,
    NormalizeMaterialCodeTool,
    RetrievalBackend,
    SearchMaterialDocsTool,
    ToolContext,
    ToolRegistry,
    ValidateCodeGenerationResultTool,
    ValidateCodeResultTool,
)


class FakeRetrievalBackend(RetrievalBackend):
    async def search(self, *, query, top_k):
        evidence = RetrievalEvidence(
            evidence_id="ev_acq_rule",
            source="ACQ-selection.pdf",
            page=12,
            content="ACQ 系列型号表示方法使用 × 分隔缸径和行程。",
            relevance=96,
            document_type="code_rule",
        )
        return RetrievalToolResult(
            ok=True,
            query=query,
            evidences=[evidence][:top_k],
            sufficient=True,
        )


def test_normalize_tool_preserves_unsupported_asterisk_for_document_analysis():
    result = asyncio.run(NormalizeMaterialCodeTool().execute("ＡＣＱ２０＊５０Ｓ"))
    assert result["normalized_code"] == "ACQ20*50S"
    assert any(item["character"] == "*" for item in result["suspicious_characters"])
    assert any(item["original"] == "Ａ" for item in result["changes"])


def test_search_records_evidence_for_same_session_validator():
    store = EvidenceStore()
    registry = ToolRegistry()
    registry.register(SearchMaterialDocsTool(FakeRetrievalBackend(), store, max_top_k=8))
    registry.register(ValidateCodeResultTool(store))
    events = []

    async def publish(event):
        events.append(event)

    context = ToolContext(
        session_id="session-a",
        task_id="task-a",
        publish_event=publish,
    )

    search_result = asyncio.run(
        registry.execute(
            "search_material_docs",
            {"query": "ACQ20*50S", "top_k": 5},
            context=context,
        )
    )
    assert search_result["evidences"][0]["evidence_id"] == "ev_acq_rule"

    validation = asyncio.run(
        registry.execute(
            "validate_code_result",
            {
                "original_code": "ACQ20*50S",
                "normalized_code": "ACQ20*50S",
                "corrected_code": "ACQ20×50S",
                "status": "corrected",
                "confidence": "high",
                "changes": [
                    {
                        "original": "*",
                        "corrected": "×",
                        "rule": "ACQ 型号规则使用乘号分隔缸径和行程",
                        "source": "document_rule",
                        "evidence_ids": ["ev_acq_rule"],
                    }
                ],
            },
            context=context,
        )
    )
    assert validation["valid"] is True
    assert validation["safe_to_use"] is True
    assert [item["type"] for item in events] == [
        "retrieval_started",
        "retrieval_completed",
        "validation_completed",
    ]
    assert all(item["title"] and item["description"] for item in events)
    assert events[1]["data"]["evidenceCount"] == 1


def test_search_keeps_first_usable_result_after_code_retry():
    class RetryRetrievalBackend(RetrievalBackend):
        def __init__(self):
            self.queries = []

        async def search(self, *, query, top_k):
            self.queries.append(query)
            if len(self.queries) == 1:
                return RetrievalToolResult(
                    ok=True,
                    query=query,
                    evidences=[
                        RetrievalEvidence(
                            evidence_id="ev-vector",
                            source="general.pdf",
                            page=1,
                            content="泛化检索结果。",
                            relevance=70,
                        )
                    ],
                    sufficient=True,
                )
            return RetrievalToolResult(
                ok=True,
                query=query,
                evidences=[
                    RetrievalEvidence(
                        evidence_id="ev-saij",
                        source="sai.pdf",
                        page=10,
                        content="SAIJ 系列资料。",
                        relevance=99,
                        match_method="partial",
                    )
                ],
                sufficient=True,
            )

    backend = RetryRetrievalBackend()
    tool = SearchMaterialDocsTool(backend, EvidenceStore(), max_top_k=5)

    result = asyncio.run(
        tool.execute(
            "查询物料编码 SAIJ80AX50-75SFAHG 的名称、规格型号、单位、状态和关键参数",
            top_k=3,
        )
    )

    assert result["ok"] is True
    assert backend.queries == [
        "查询物料编码 SAIJ80AX50-75SFAHG 的名称、规格型号、单位、状态和关键参数",
        "SAIJ80AX50-75SFAHG",
    ]
    assert result["query"] == "查询物料编码 SAIJ80AX50-75SFAHG 的名称、规格型号、单位、状态和关键参数"
    assert result["evidences"][0]["evidence_id"] == "ev-vector"
    assert result["warnings"] == []


def test_search_uses_code_retry_when_first_result_is_empty():
    class RetryRetrievalBackend(RetrievalBackend):
        def __init__(self):
            self.queries = []

        async def search(self, *, query, top_k):
            self.queries.append(query)
            if len(self.queries) == 1:
                return RetrievalToolResult(
                    ok=True,
                    query=query,
                    evidences=[],
                    sufficient=False,
                )
            return RetrievalToolResult(
                ok=True,
                query=query,
                evidences=[
                    RetrievalEvidence(
                        evidence_id="ev-saij",
                        source="sai.pdf",
                        page=10,
                        content="SAIJ 系列资料。",
                        relevance=99,
                        match_method="partial",
                    )
                ],
                sufficient=True,
            )

    backend = RetryRetrievalBackend()
    tool = SearchMaterialDocsTool(backend, EvidenceStore(), max_top_k=5)

    result = asyncio.run(
        tool.execute(
            "查询物料编码 SAIJ80AX50-75SFAHG 的名称、规格型号、单位、状态和关键参数",
            top_k=3,
        )
    )

    assert result["ok"] is True
    assert backend.queries == [
        "查询物料编码 SAIJ80AX50-75SFAHG 的名称、规格型号、单位、状态和关键参数",
        "SAIJ80AX50-75SFAHG",
    ]
    assert result["query"] == "SAIJ80AX50-75SFAHG"
    assert result["evidences"][0]["evidence_id"] == "ev-saij"
    assert "纯编码补充检索" in result["warnings"][0]


def test_validator_rejects_evidence_from_another_session():
    store = EvidenceStore()
    asyncio.run(store.record("session-a", ["ev_acq_rule"]))
    tool = ValidateCodeResultTool(store)
    result = asyncio.run(
        tool.execute(
            original_code="ACQ20*50S",
            normalized_code="ACQ20*50S",
            corrected_code="ACQ20×50S",
            status="corrected",
            confidence="high",
            changes=[
                {
                    "original": "*",
                    "corrected": "×",
                    "rule": "文档规则",
                    "source": "document_rule",
                    "evidence_ids": ["ev_acq_rule"],
                }
            ],
            context=ToolContext(session_id="session-b"),
        )
    )
    assert result["valid"] is False
    assert result["status"] == "needs_review"
    assert "未检索到的证据" in result["issues"][0]


def test_validator_rejects_unsubstantiated_structural_change():
    result = asyncio.run(
        ValidateCodeResultTool(EvidenceStore()).execute(
            original_code="ACQ20*50S",
            normalized_code="ACQ20*50S",
            corrected_code="ACQ20×50S",
            status="corrected",
            confidence="medium",
            changes=[],
            context=ToolContext(session_id="session-a"),
        )
    )
    assert result["valid"] is False
    assert result["safe_to_use"] is False
    assert any("缺少 document_rule" in issue for issue in result["issues"])


def test_needs_review_is_valid_but_not_safe_to_use():
    result = asyncio.run(
        ValidateCodeResultTool(EvidenceStore()).execute(
            original_code="ACQ20*50S",
            normalized_code="ACQ20*50S",
            corrected_code="ACQ20*50S",
            status="needs_review",
            confidence="low",
            changes=[],
            context=ToolContext(session_id="session-a"),
        )
    )
    assert result["valid"] is True
    assert result["safe_to_use"] is False


def test_code_generation_validator_accepts_recorded_evidence():
    store = EvidenceStore()
    asyncio.run(store.record("session-a", ["ev_code_rule"]))
    tool = ValidateCodeGenerationResultTool(store)
    result = asyncio.run(
        tool.execute(
            generated_code="ACQJ40X125-30SB",
            status="success",
            user_parameters={"系列": "ACQ", "缸径": "40", "行程": "125"},
            missing_parameters=[],
            conflicts=[],
            evidence_ids=["ev_code_rule"],
            explanation="根据订购码字段顺序生成",
            context=ToolContext(session_id="session-a"),
        )
    )
    assert result["valid"] is True
    assert result["safe_to_use"] is True
    assert result["status"] == "success"


def test_code_generation_validator_rejects_missing_evidence():
    tool = ValidateCodeGenerationResultTool(EvidenceStore())
    result = asyncio.run(
        tool.execute(
            generated_code="ACQJ40X125-30SB",
            status="success",
            user_parameters={"系列": "ACQ"},
            missing_parameters=[],
            conflicts=[],
            evidence_ids=["ev_unknown"],
            explanation="根据订购码字段顺序生成",
            context=ToolContext(session_id="session-a"),
        )
    )
    assert result["valid"] is False
    assert result["safe_to_use"] is False
    assert result["status"] == "needs_review"
    assert result["missing_evidence_ids"] == ["ev_unknown"]


def test_code_generation_validator_rejects_success_with_missing_parameters():
    tool = ValidateCodeGenerationResultTool(EvidenceStore())
    result = asyncio.run(
        tool.execute(
            generated_code="",
            status="success",
            user_parameters={"系列": "ACQ"},
            missing_parameters=["行程"],
            conflicts=[],
            evidence_ids=[],
            explanation="缺少行程",
            context=ToolContext(session_id="session-a"),
        )
    )
    assert result["valid"] is False
    assert any("缺失关键参数" in issue for issue in result["issues"])
