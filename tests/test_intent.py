from material_agent.intent import (
    classify_intent,
    parse_model_intent,
    should_use_model_router,
)


def test_rule_router_handles_diverse_material_query_phrasing():
    decision = classify_intent("帮我看一下 ACQJ40X125-30SB 这个型号代表什么")
    assert decision.name == "material_query"
    assert decision.confidence >= 0.8
    assert decision.skills == ["material-query"]
    assert decision.required_tools == ["query_material"]


def test_rule_router_handles_correction_phrasing():
    decision = classify_intent("ACQ20*50S 这个编码能不能用，有没有问题")
    assert decision.name == "code_correction"
    assert decision.skills == ["material-code-correction"]
    assert "validate_code_result" in decision.required_tools


def test_rule_router_loads_correction_skill_for_bom_review():
    decision = classify_intent(
        "帮我审批这个BOM，子项物料编码 3.01.A223696-0004 2.01.B008077-0002"
    )
    assert decision.name == "bom_review"
    assert decision.skills == ["material-bom-review"]
    assert "parse_bom_table" in decision.required_tools
    assert "query_material_batch" in decision.required_tools


def test_rule_router_marks_ambiguous_chinese_for_model_router():
    decision = classify_intent("这个帮我处理一下")
    assert decision.confidence < 0.8
    assert should_use_model_router(decision, "这个帮我处理一下", threshold=0.8) is True


def test_rule_router_does_not_route_greetings_to_model_router():
    decision = classify_intent("你好")
    assert decision.name == "general"
    assert should_use_model_router(decision, "你好", threshold=0.8) is False


def test_model_intent_parser_accepts_structured_json():
    decision = parse_model_intent(
        {
            "intent": "code_generation",
            "confidence": 0.91,
            "requiredSkills": ["material-code-generation"],
            "requiredTools": ["query_code"],
            "missingFields": ["安装方式"],
            "reason": "用户要求按参数生成编码",
        },
        classify_intent("帮我配一个编码"),
    )
    assert decision.name == "code_generation"
    assert decision.source == "model"
    assert decision.skills == ["material-code-generation"]
    assert decision.required_tools == ["query_code", "validate_code_generation_result"]
    assert decision.missing_fields == ["安装方式"]


def test_rule_router_includes_generation_validator():
    decision = classify_intent("帮我根据缸径40和行程125生成ACQ订购码")
    assert decision.name == "code_generation"
    assert decision.required_tools == ["query_code", "validate_code_generation_result"]
