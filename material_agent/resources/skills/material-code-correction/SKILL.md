---
name: material-code-correction
description: 物料编码纠错：对已有工业物料编码执行固定字符规范化、型号规则检索、证据分析和确定性校验。用户要求纠错、检查格式、判断是否合法，或型号包含全角字符、星号及可疑 x/X 时加载；不要用于从零生成新编码。
---

# 物料编码纠错

1. 把用户原始编码原样传给 `normalize_material_code`，保留 original_code、normalized_code、changes 和 suspicious_characters。
2. 首次调用 `search_material_docs` 时使用完整原始编码作为 `query`。
3. 证据不足时，第二次检索 normalized_code；仍不足时，只能用已有证据支持的系列名检索“系列名 + 型号表示方法/订购码/编码规则”。最多检索三次。
4. `*`、`x`、`X` 不能无条件互换；只有资料明确支持该系列的分隔符或字段规则时才能修改。
5. 每个结构性修改使用 source=`document_rule`，并关联本 task 检索返回的 evidence_id；不要引用上一轮或其他任务的证据。固定字符修改使用 source=`fixed_symbol`。
6. 分析完成后调用 `validate_code_result`。valid=false 时按 issues 修正后最多再校验一次。
7. 在输出最终纠错结论前调用 `query_erp_inventory`。如果 `validate_code_result.safe_to_use=true` 且存在 corrected/unchanged 编码，查询该编码；否则查询用户原始编码并在备注中标明“纠错结论未安全确认，仅作库存检索参考”。
8. 证据不足、规则冲突、校验失败或可疑字符无法判断时返回 `needs_review`；该状态不能使用 high 置信度，也不能把候选称为正式订购码。
9. 组合任务要求“纠错后再解析”时，只有 `validate_code_result.safe_to_use=true` 且状态为 corrected 或 unchanged，才继续加载 `material-query` 并用纠正后的单个编码调用 `query_material`；needs_review 时停止确定性推导。
10. 固定输出 `ERP库存查询` 表格，列名为：`查询型号 | 查询状态 | 匹配数量 | 库存/可用信息 | 备注`。ERP 查询失败或无匹配不能作为编码错误的证据。
