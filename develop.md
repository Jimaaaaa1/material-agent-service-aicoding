# Material Agent 后续优化路线

本文用于记录 `material-agent-service-aicoding` 后续演进思路。当前工程定位是“轻量自研 Agent 框架”，不是直接迁移到 LangGraph、AutoGen、CrewAI 等第三方框架。短期目标是把现有物料 Agent 做稳、做可解释、做方便前端展示；只有当业务复杂度明显上升时，再引入更重的编排框架。

## 当前判断

当前工程已经具备主流 Agent 的核心骨架：

```text
AgentRuntime       Agent 编排
Intent Router      保守意图判断
SkillRegistry      业务规范加载
ToolRegistry       工具注册和权限校验
EvidenceStore      当前会话证据约束
SessionStore       会话、checkpoint、事件落盘
SSE Event          前端工作台事件流
Structured Result  resultType、sources、warnings
Logging            结构化运行日志
```

因此当前不建议推倒重写。更合适的方向是：继续保留轻量架构，逐步补齐生产 Agent 所需的确定性、状态管理、评测和运维能力。

## 设计原则

- 优先保证业务确定性，不追求开放域自治。
- 模型负责理解和生成，服务端负责边界、权限、证据和协议。
- 任何物料事实必须来自 Tool 或知识库，不依赖模型记忆。
- 前端协议保持稳定，后端内部事件可以继续细化。
- 能用确定性代码完成的，不交给模型自由发挥。
- 阶段性优化要能被测试、日志或评测集验证。

## 阶段一：展示与联调稳定

适用时机：当前对甲方展示、前端联调、接口行为需要稳定。

### 1. 固化典型业务样例

目标：形成一组固定测试问题，用来验证每次修改后 Agent 是否还稳定。

建议样例：

```text
请解析 ACQJ40X125-30SB
请查询 SFD800 是什么物料
请检查 ACQ20*50S 是否有误
根据缸径 40、行程 125 生成对应编码
请给出某型号的资料来源和页码
```

建议产物：

```text
tests/golden_cases/
scripts/run_golden_cases.py
docs/test_cases.md
```

收益：每次调整 prompt、Skill、Tool 后，可以快速发现回归。

### 2. 完善流式事件语义

当前 SSE 已有：

```text
type
stage
status
info
eventType
data
```

后续可以继续补：

```text
progress      当前阶段进度，0-100，可选
displayMode   timeline | token | table | warning | final
severity      info | warning | error
durationMs    工具或阶段耗时
```

收益：前端无需理解所有 Agent 内部事件，也能稳定展示时间线、进度、告警和最终结果。

### 3. 强化测试脚本

当前 `test.py` 已可测试 health、chat、stream。后续可加：

```text
--save-events        保存 SSE 原始事件到文件
--expect-result-type 校验 resultType
--repeat N           连续请求 N 次观察稳定性
--case-file          从 JSON/YAML 读取测试用例
```

收益：联调和演示前可以快速跑一遍冒烟测试。

## 阶段二：业务确定性增强

适用时机：发现模型偶发不按流程调用工具、答案格式不稳定、需要减少人工兜底。

### 1. 意图路由升级（已完成基础版）

当前 `intent.py` 已升级为两层：

```text
规则路由：明显任务直接判断
模型路由：模糊任务调用小模型输出结构化 intent
```

推荐输出：

```json
{
  "intent": "material_query | code_generation | code_correction | doc_search | general",
  "confidence": 0.86,
  "requiredSkills": ["material-query"],
  "requiredTools": ["query_material"],
  "missingFields": []
}
```

触发条件：用户问题表达越来越多样，关键词路由开始不够用。

后续重点不再是框架改造，而是持续补充真实用户表达样例，把误判样例加入规则、golden case 或模型路由评测集中。

### 2. 最终输出结构化协议增强

当前响应已有：

```text
answer
resultType
sources
warnings
toolTrace
```

后续可以增加：

```text
summary          一句话结论
parameters       结构化参数列表
corrections      编码纠错明细
candidates       多候选编码
nextQuestions    缺参时建议追问
confidence       high | medium | low
```

收益：前端可以做表格、来源卡片、候选对比，不再解析自然语言。

### 3. 编码生成增加专用校验器

当前 `validate_code_result` 更偏已有编码纠错。编码生成场景后续可加：

```text
validate_generated_code
```

它应校验：

```text
用户关键参数是否齐全
候选编码是否有资料来源
候选之间差异是否清楚
是否需要用户确认
是否禁止无依据拼接编码
```

收益：编码生成比编码查询风险更高，需要独立 guardrail。

## 阶段三：RAG 与工具能力增强

适用时机：Agent 已能稳定调用物料服务，但答案质量受检索质量限制。

### 1. 补齐 HTTP 纯检索接口

当前 Agent HTTP 模式需要原 RAG 服务提供：

```text
POST /api/v1/searchMaterialDocs
```

建议返回：

```text
evidenceId
source
page
content
relevance
documentType
matchMethod
warnings
sufficient
```

收益：Agent 可以做证据分析、纠错校验和来源展示，而不是只依赖完整生成式问答。

### 2. 增加资料页读取工具

当检索摘要不够时，Agent 可以调用：

```text
read_material_doc_page
```

输入：

```text
source
page
```

输出：

```text
pageText
images
tables
```

收益：复杂纠错、编码规则判断、资料页展示会更可靠。

### 3. 增加重排与证据质量标记

检索结果不应只看相似度。建议增加：

```text
directSupport     是否直接支持结论
ruleEvidence      是否是型号规则页
parameterEvidence 是否是参数页
conflict          是否与其他资料冲突
```

收益：减少“检索到了但不支持结论”的误用。

## 阶段四：状态与生产化

适用时机：准备上线、多用户使用、多实例部署或长时间运行。

### 1. SessionStore 替换为 Redis 或数据库

当前文件会话适合单实例展示，不适合多 worker。

建议迁移：

```text
会话历史       Redis/Postgres
checkpoint     Redis/Postgres
runtime events Redis Stream/Postgres JSONB
EvidenceStore  Redis，按 session 设置 TTL
```

收益：

```text
支持多实例
支持 TTL
支持恢复和查询
降低文件 IO 风险
```

### 2. 增加限流和并发保护

建议维度：

```text
按 API Key 限流
按 session 串行 turn
按模型并发限制
按物料后端并发限制
按单任务最大耗时限制
```

收益：防止展示或生产环境中单用户拖垮模型或 RAG 服务。

### 3. 增加指标监控

建议指标：

```text
agent_request_total
agent_request_duration_seconds
agent_tool_call_total
agent_tool_duration_seconds
agent_error_total
agent_result_type_total
material_backend_error_total
sse_disconnect_total
```

收益：可以量化稳定性、延迟、失败率和工具调用质量。

## 阶段五：工作流框架演进

适用时机：单个 `AgentRuntime` 循环变得难维护，业务流程出现明确分支、审批、暂停恢复和并行步骤。

### 1. 借鉴 LangGraph 的状态机思想

不一定马上引入 LangGraph，但可以先按它的思想拆分：

```text
intent_node
skill_node
retrieval_node
tool_node
validation_node
final_node
```

状态对象：

```text
TaskState {
  sessionId
  taskId
  intent
  loadedSkills
  messages
  evidences
  toolTrace
  resultType
  finalAnswer
}
```

收益：流程更清晰，可测试性更强。

### 2. 何时真的引入 LangGraph

触发条件：

```text
需要人机审批后恢复
需要任务暂停/继续
需要失败后从中间节点恢复
需要并行检索/并行工具
需要 time travel/debug checkpoint
```

不建议为了“看起来主流”而引入。引入框架必须解决真实问题。

### 3. 何时考虑 AutoGen/CrewAI

只有当业务真的需要多个角色协作时再考虑，例如：

```text
资料检索员
编码分析员
纠错校验员
采购/库存查询员
人工审核代理
报告撰写员
```

当前物料 Agent 仍以单 Agent + 多工具更合适。

## 与 Claude Code 工作方式的对应

Claude Code 的工作循环是：

```text
Gather Context -> Take Action -> Verify Results -> Repeat
```

物料 Agent 可以对应为：

```text
识别任务 -> 加载 Skill -> 检索资料 -> 调用工具 -> 校验证据 -> 输出结果 -> 记录事件
```

因此后续优化重点不是让模型更“自由”，而是让每一步都有状态、证据、事件和校验。

## 推荐优先级

### P0：当前最值得做

```text
1. 建立 golden case 测试集
2. 完善 HTTP 纯检索接口
3. 增强最终结构化输出
4. 扩展 test.py 支持 case-file 和事件保存
```

### P1：联调稳定后做

```text
1. 增加资料页读取工具
2. 增加编码生成校验器
3. 增加 SSE progress/displayMode/severity
4. 增加更细工具错误码和重试策略
```

### P2：生产化前做

```text
1. SessionStore/EvidenceStore 迁移 Redis 或数据库
2. 增加限流、指标和审计日志
3. 增加任务取消、超时和恢复机制
4. 建立回归评测报告
```

### P3：复杂业务后再评估

```text
1. LangGraph 式状态机改造
2. 多 Agent 协作框架
3. MCP Server 暴露物料工具
4. 人机审批工作流
```

## 每次优化前的评估问题

做任何较大优化前，先回答：

```text
这个优化解决的是展示问题、准确率问题、稳定性问题，还是生产运维问题？
是否能用测试或指标证明优化有效？
是否会影响前端 SSE 协议？
是否会影响原物料 RAG 服务？
失败时是否能回退？
是否真的需要框架，还是轻量代码即可？
```

## 当前验证命令

在 `flash_attn_env` 中验证：

```bash
PYTHONPATH=. /home/zhd/anaconda3/envs/flash_attn_env/bin/python -m pytest -q
/home/zhd/anaconda3/envs/flash_attn_env/bin/python -m compileall material_agent tests test.py
```

当前最近一次验证结果：

```text
32 passed
compileall passed
```
