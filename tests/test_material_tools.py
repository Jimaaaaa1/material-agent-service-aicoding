import asyncio

from material_agent.config import Settings
from material_agent.schemas import MaterialToolResult, RetrievalEvidence, RetrievalToolResult
from material_agent.tools import EvidenceStore, ToolContext, ValidateCodeGenerationResultTool
from material_agent.tools.evidence import RetrievalBackend
from material_agent.tools.base import ToolRegistry
from material_agent.tools.material import (
    MaterialBackend,
    MaterialQueryTool,
    RetrievalMaterialBackend,
    _parse_sse_response,
    _parse_static_response,
    build_material_backend,
)


class FakeBackend(MaterialBackend):
    async def query(self, *, question, operation, history=None):
        return MaterialToolResult(ok=True, operation=operation, answer=f"answer:{question}")


def test_static_response_is_normalized():
    result = _parse_static_response(
        {
            "status": 1,
            "data": [
                {
                    "answer": "SFD800 是测试物料",
                    "referenceList": [{"source": "manual.pdf", "relevance": 91}],
                }
            ],
        },
        "query_material",
    )
    assert result.ok is True
    assert result.references[0].source == "manual.pdf"


def test_sse_response_is_normalized():
    text = "\n".join(
        [
            'data: {"type":"metadata","data":{"referenceList":[{"source":"a.pdf","relevance":88}]}}',
            'data: {"type":"content","content":"hello "}',
            'data: {"type":"content","content":"world"}',
            "data: [DONE]",
        ]
    )
    result = _parse_sse_response(text, "query_material")
    assert result.ok is True
    assert result.answer == "hello world"
    assert result.references[0].relevance == 88


def test_tools_are_registered_and_executable():
    registry = ToolRegistry()
    registry.register(MaterialQueryTool("query_material", FakeBackend()))
    registry.register(MaterialQueryTool("query_code", FakeBackend()))
    assert registry.names() == ["query_material", "query_code"]
    result = asyncio.run(registry.execute("query_material", {"question": "SFD800"}))
    assert result["ok"] is True
    assert result["answer"] == "answer:SFD800"


def test_tool_does_not_send_base64_image_to_model():
    class ImageBackend(MaterialBackend):
        async def query(self, *, question, operation, history=None):
            return MaterialToolResult(
                ok=True,
                operation=operation,
                answer="answer",
                references=[
                    {"source": "manual.pdf", "relevance": 90, "image": "base64-data"}
                ],
            )

    tool = MaterialQueryTool("query_material", ImageBackend())
    result = asyncio.run(tool.execute("SFD800"))
    reference = result["references"][0]
    assert "image" not in reference
    assert reference["image_available"] is True


def test_tool_limits_references_by_material_search_max_top_k():
    class ManyReferencesBackend(MaterialBackend):
        def __init__(self):
            self.settings = Settings(
                _env_file=None,
                agent_deployment_mode="local",
                material_search_max_top_k=2,
            )

        async def query(self, *, question, operation, history=None):
            return MaterialToolResult(
                ok=True,
                operation=operation,
                answer="answer",
                references=[
                    {"source": "manual-1.pdf", "relevance": 90},
                    {"source": "manual-2.pdf", "relevance": 80},
                    {"source": "manual-3.pdf", "relevance": 70},
                ],
            )

    tool = MaterialQueryTool("query_material", ManyReferencesBackend())
    result = asyncio.run(tool.execute("SFD800"))
    assert [item["source"] for item in result["references"]] == [
        "manual-1.pdf",
        "manual-2.pdf",
    ]


def test_retrieval_material_backend_returns_evidence_for_agent_synthesis():
    class FakeRetrievalBackend(RetrievalBackend):
        def __init__(self):
            self.query = ""

        async def search(self, *, query, top_k):
            self.query = query
            assert query == "SFD800"
            assert top_k == 2
            return RetrievalToolResult(
                ok=True,
                query=query,
                sufficient=True,
                evidences=[
                    RetrievalEvidence(
                        evidence_id="ev-1",
                        source="manual.pdf",
                        page=3,
                        relevance=92,
                        content="SFD800 的行程为 800mm。",
                    ),
                    RetrievalEvidence(
                        evidence_id="ev-2",
                        source="manual.pdf",
                        page=4,
                        relevance=80,
                        content="SFD 系列为测试资料。",
                    ),
                    RetrievalEvidence(
                        evidence_id="ev-3",
                        source="manual.pdf",
                        page=5,
                        relevance=70,
                        content="不应超过 top_k。",
                    ),
                ],
            )

    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        material_api_mode="retrieval",
        material_search_max_top_k=2,
    )
    backend = RetrievalMaterialBackend(settings, FakeRetrievalBackend())
    tool = MaterialQueryTool("query_material", backend)

    result = asyncio.run(tool.execute("SFD800"))

    assert result["ok"] is True
    assert "SFD800 的行程为 800mm" in result["answer"]
    assert backend.retrieval_backend.query == "SFD800"
    assert [item["evidence_id"] for item in result["evidences"]] == ["ev-1", "ev-2"]
    assert [item["source"] for item in result["references"]] == ["manual.pdf", "manual.pdf"]


def test_retrieval_material_event_includes_image_and_pdf_urls():
    class RetrievalLikeBackend(MaterialBackend):
        async def query(self, *, question, operation, history=None):
            return MaterialToolResult(
                ok=True,
                operation=operation,
                answer="answer",
                references=[
                    {"source": "manual.pdf", "page": 12, "relevance": 90},
                ],
                raw={
                    "retrieval_mode": True,
                    "sufficient": True,
                    "warnings": [],
                    "evidences": [
                        {
                            "evidence_id": "ev-1",
                            "source": "manual.pdf",
                            "page": 12,
                            "content": "rule",
                            "relevance": 90,
                            "image": "http://rag/static/images/manual_12.jpg",
                            "pdf": "http://rag/static/pdf/manual.pdf",
                        }
                    ],
                },
            )

    events = []

    async def publish(event):
        events.append(event)

    tool = MaterialQueryTool("query_material", RetrievalLikeBackend())
    result = asyncio.run(
        tool.execute(
            "查询物料编码 ACQJ40X125-30SB 的关键参数",
            context=ToolContext(session_id="session-a", publish_event=publish),
        )
    )

    assert result["ok"] is True
    event = next(item for item in events if item["type"] == "material_query_completed")
    reference = event["data"]["references"][0]
    assert reference["image"] == "http://rag/static/images/manual_12.jpg"
    assert reference["pdf"] == "http://rag/static/pdf/manual.pdf"
    assert reference["imageAvailable"] is True


def test_retrieval_material_backend_keeps_first_usable_result_after_code_retry():
    class RetryRetrievalBackend(RetrievalBackend):
        def __init__(self):
            self.queries = []

        async def search(self, *, query, top_k):
            self.queries.append(query)
            if len(self.queries) == 1:
                return RetrievalToolResult(
                    ok=True,
                    query=query,
                    sufficient=True,
                    evidences=[
                        RetrievalEvidence(
                            evidence_id="ev-vector",
                            source="general.pdf",
                            page=1,
                            relevance=70,
                            content="泛化检索结果。",
                        )
                    ],
                )
            return RetrievalToolResult(
                ok=True,
                query=query,
                sufficient=True,
                evidences=[
                    RetrievalEvidence(
                        evidence_id="ev-saij",
                        source="sai.pdf",
                        page=10,
                        relevance=99,
                        content="SAIJ 系列资料。",
                        match_method="partial",
                    )
                ],
            )

    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        material_api_mode="retrieval",
        material_search_max_top_k=3,
    )
    retrieval_backend = RetryRetrievalBackend()
    backend = RetrievalMaterialBackend(settings, retrieval_backend)

    result = asyncio.run(
        backend.query(
            question="查询物料编码 SAIJ80AX50-75SFAHG 的名称、规格型号、单位、状态和关键参数",
            operation="query_material",
        )
    )

    assert result.ok is True
    assert retrieval_backend.queries == [
        "查询物料编码 SAIJ80AX50-75SFAHG 的名称、规格型号、单位、状态和关键参数",
        "SAIJ80AX50-75SFAHG",
    ]
    assert result.raw is not None
    assert result.raw["evidences"][0]["evidence_id"] == "ev-vector"
    assert result.raw["warnings"] == []


def test_retrieval_material_backend_uses_code_retry_when_first_result_is_empty():
    class RetryRetrievalBackend(RetrievalBackend):
        def __init__(self):
            self.queries = []

        async def search(self, *, query, top_k):
            self.queries.append(query)
            if len(self.queries) == 1:
                return RetrievalToolResult(
                    ok=True,
                    query=query,
                    sufficient=False,
                    evidences=[],
                )
            return RetrievalToolResult(
                ok=True,
                query=query,
                sufficient=True,
                evidences=[
                    RetrievalEvidence(
                        evidence_id="ev-saij",
                        source="sai.pdf",
                        page=10,
                        relevance=99,
                        content="SAIJ 系列资料。",
                        match_method="partial",
                    )
                ],
            )

    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        material_api_mode="retrieval",
        material_search_max_top_k=3,
    )
    retrieval_backend = RetryRetrievalBackend()
    backend = RetrievalMaterialBackend(settings, retrieval_backend)

    result = asyncio.run(
        backend.query(
            question="查询物料编码 SAIJ80AX50-75SFAHG 的名称、规格型号、单位、状态和关键参数",
            operation="query_material",
        )
    )

    assert result.ok is True
    assert retrieval_backend.queries == [
        "查询物料编码 SAIJ80AX50-75SFAHG 的名称、规格型号、单位、状态和关键参数",
        "SAIJ80AX50-75SFAHG",
    ]
    assert result.raw is not None
    assert result.raw["evidences"][0]["evidence_id"] == "ev-saij"
    assert "纯编码补充检索" in result.raw["warnings"][0]


def test_build_material_backend_uses_retrieval_mode():
    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        material_api_mode="retrieval",
    )

    backend = build_material_backend(settings)

    assert isinstance(backend, RetrievalMaterialBackend)
    asyncio.run(backend.aclose())


def test_build_material_backend_reuses_shared_retrieval_backend():
    class SharedRetrievalBackend(RetrievalBackend):
        async def search(self, *, query, top_k):
            return RetrievalToolResult(ok=True, query=query)

    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        material_api_mode="retrieval",
    )
    retrieval_backend = SharedRetrievalBackend()

    backend = build_material_backend(settings, retrieval_backend)

    assert isinstance(backend, RetrievalMaterialBackend)
    assert backend.retrieval_backend is retrieval_backend


def test_retrieval_query_code_records_evidence_for_generation_validator():
    class FakeRetrievalBackend(RetrievalBackend):
        async def search(self, *, query, top_k):
            return RetrievalToolResult(
                ok=True,
                query=query,
                sufficient=True,
                evidences=[
                    RetrievalEvidence(
                        evidence_id="ev-code",
                        source="code-rule.pdf",
                        page=8,
                        relevance=95,
                        content="ACQ 订购码按系列、缸径、行程和后缀顺序拼接。",
                    )
                ],
            )

    settings = Settings(
        _env_file=None,
        agent_deployment_mode="local",
        material_api_mode="retrieval",
        material_search_max_top_k=2,
    )
    store = EvidenceStore()
    backend = RetrievalMaterialBackend(settings, FakeRetrievalBackend())
    query_tool = MaterialQueryTool("query_code", backend, store)
    validator = ValidateCodeGenerationResultTool(store)
    context = ToolContext(session_id="session-a")

    query_result = asyncio.run(query_tool.execute("生成 ACQ 编码", context=context))
    assert query_result["evidences"][0]["evidence_id"] == "ev-code"

    validation = asyncio.run(
        validator.execute(
            generated_code="ACQJ40X125-30SB",
            status="success",
            user_parameters={"系列": "ACQ", "缸径": "40", "行程": "125"},
            evidence_ids=["ev-code"],
            context=context,
        )
    )
    assert validation["safe_to_use"] is True
