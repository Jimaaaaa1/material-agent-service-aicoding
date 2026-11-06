# Material Agent Service

面向工业物料场景的 Tool-calling Agent。该工程独立于现有生产 RAG，并提供受约束的自主规划能力。当前注册多项工具：

- `load_skill`：按需加载某个业务 Skill 的完整规范；启动时只向模型提供摘要目录。
- `normalize_material_code`：按固定字符规则规范编码，并标记需要文档判断的可疑字符。
- `search_material_docs`：只检索原始资料证据，不生成最终答案。
- `validate_code_result`：按当前会话的 evidenceId 校验纠错结论。
- `query_material`：解析物料编码、查询参数与引用；默认只从外部服务检索资料证据，最终答案由 Agent 生成。
- `query_code`：按系列和技术参数查询或生成物料编码；默认只从外部服务检索资料证据，最终答案由 Agent 生成。
- `query_erp_inventory`：查询单个型号、订购码或物料编码的 ERP 预览库存；物料解析、纠错和编码生成类回答在最终输出前必须调用。
- `query_erp_inventory_batch`：批量查询 BOM 或多物料任务的 ERP 预览库存；`material-doc-search` 纯文献检索任务不调用 ERP。

Agent 模型使用 OpenAI-compatible API；物料资料检索统一走一个 evidence contract，并通过 HTTP 调用外部 `/api/v1/searchMaterialDocs` 服务。旧 `/api/v1/queryMaterial*` 问答接口仅作为 legacy 兼容路径保留。

当前版本：`0.8.0`。

## 架构与处理流程

```text
用户 / 前端
    -> POST /api/v1/agent/chat
    -> Agent 判断意图并规划任务
       -> 从摘要目录选择 Skill，并通过 load_skill 按需加载全文
       -> 编码纠错：normalize -> search -> analyze -> validate
       -> 已有编码查询：query_material
       -> 按参数求编码：query_code
       -> 开放式资料查询：search_material_docs
    -> Material Evidence Backend
       -> http：调用 /api/v1/searchMaterialDocs 获取资料证据
       -> legacy static/stream：仅兼容旧 /api/v1/queryMaterial* 问答接口
    -> Agent 汇总答案、错误与资料来源
    -> 持久化会话、checkpoint 与 runtime events
    -> 返回 answer + toolTrace + sessionId
```

## 渐进式 Skills

系统不会把所有业务规范永久塞入系统提示词。启动时 `SkillRegistry` 只读取每个 `SKILL.md` 的 `name` 和 `description`；Agent 判断任务后调用 `load_skill`，才会读取所选 Skill 的正文。每个任务默认最多加载两个 Skill，避免上下文膨胀和规则互相干扰。

当前包含 5 个业务 Skill：

- `material-bom-review`：BOM 审批、结构化解析、批量编码规范化、资料查询和 ERP 库存查询。
- `material-code-correction`：可疑编码纠错与证据校验流程。
- `material-query`：已有编码的解析与参数查询。
- `material-code-generation`：按系列和技术参数生成/匹配编码。
- `material-doc-search`：开放式资料检索与基于证据的回答。

每个 Skill 的 `name` 和 `description` 写在对应 `SKILL.md` 文件开头的 YAML frontmatter 中。`SkillRegistry` 启动时只读取这两个字段，用于 `/api/v1/agent/skills` 返回目录、拼接系统提示词里的 Skill 摘要，以及限制 `load_skill` 的 `skill_name` 枚举；正文只有在加载该 Skill 时才读取。

例如 `ACQ20*50S` 的典型规划是：`load_skill(material-code-correction)` → `normalize_material_code` → `search_material_docs` → 证据分析 → `validate_code_result` → 输出。即使模型跳过加载步骤，Tool 注册表也会返回 `skill_required`，不会直接执行业务工具。

资料检索服务作为独立 API 服务运行。Agent 服务不加载 FAISS、reranker、本地大模型或相邻物料项目代码，只通过 HTTP 获取 evidence。

## 原子纠错工作流

例如输入 `ACQ20*50S`，Agent 按以下约束执行：

```text
保留原始编码
  -> normalize_material_code（* 不做无依据替换）
  -> search_material_docs
  -> 根据 evidenceId 对应资料分析
  -> validate_code_result
  -> valid=true：输出纠错/不变结论
  -> valid=false 或证据不足：输出 needs_review
```

检索证据按 sessionId 写入内存中的有界 EvidenceStore。`validate_code_result` 只接受当前会话实际检索到的 evidenceId，避免模型引用不存在或来自其他会话的资料。服务重启后证据账本清空，不影响已持久化的聊天记录。

`query_material` 与 `query_code` 继续保留为 Agent 业务工具名，但它们不是独立的外部参考文献接口。默认 `MATERIAL_API_MODE=retrieval` 下，`search_material_docs`、`query_material`、`query_code` 共用同一个 HTTP 资料检索后端，只调用 `/api/v1/searchMaterialDocs`。最终业务回答由主 Agent 基于本轮 evidence 生成。

`stream/static` 仍可作为旧 RAG 问答兼容模式使用，但只用于迁移或回滚，不作为新 Agent 主路径。新能力不要再增加第二套参考文献搜索接口。

### 唯一资料检索契约

HTTP 后端要求物料服务提供：

```http
POST /api/v1/searchMaterialDocs
Content-Type: application/json
X-API-Key: <material-key>

{"query":"ACQ20*50S","topK":5}
```

响应中的 `data.evidences[]` 至少应包含 `source` 和可供分析的 `content`，建议同时返回 `evidenceId`、`page`、`relevance`、`documentType` 与 `matchMethod`。如果接口返回 404，Tool 会返回 `retrieval_endpoint_unavailable`，不会静默降级为生成式问答。

当前 `rag_api_tz` 已提供该薄接口，并通过 `/api/v1/tools` 暴露外部工具清单。后续新增外部工具时，建议先在 `rag_api_tz` 中提供独立接口和清单描述，再在主 Agent 中增加对应 Tool/Skill 编排。

## 实施阶段

1. **当前阶段：API 编排**
   - Agent 使用云端或内网 OpenAI-compatible 模型。
   - 物料 Tool 通过 HTTP 调用外部工具服务，默认只使用纯检索能力。
   - 保留原 API，不改变现有前端流量。
2. **资料检索服务联调阶段**
   - 独立启动物料资料检索 API 服务。
   - Agent 通过 `MATERIAL_API_BASE_URL` 和 `MATERIAL_SEARCH_API_PATH` 调用 `/api/v1/searchMaterialDocs`，验证 evidence 契约。
3. **能力细分阶段（Agent 侧已完成）**
   - 已注册 `normalize_material_code`、`search_material_docs`、`validate_code_result` 原子 Tool。
   - HTTP 模式默认调用 `rag_api_tz` 的纯检索薄接口。
   - 后续可以继续增加资料页读取接口和面向编码生成的专用校验器。
4. **生产加固阶段**
   - 当前已支持文件会话、checkpoint 和结构化运行事件。
   - 多实例部署时进一步切换 Redis，并增加限流、指标与审计。
   - 回归数据集比较旧 API 与 Agent 的准确率、引用命中和延迟。
5. **可选 MCP 阶段**
   - 仅当多个 Agent 客户端需要复用物料工具时再增加 MCP Server。

## 在 conda agent 环境安装

```powershell
conda activate agent
cd D:\agent\material-agent-service
python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

填写 `.env`：

```dotenv
APP_ENV=development
LOG_LEVEL=INFO
LOG_FORMAT=json
AGENT_DEPLOYMENT_MODE=local
AGENT_MODEL=material-qwen
AGENT_BASE_URL=http://模型服务器:8001/v1
AGENT_API_KEY=与 material-llm-service 的 SERVICE_API_KEY 相同
AGENT_EMPTY_RESPONSE_RETRIES=2
AGENT_TOOL_RESULT_MAX_CHARS=12000
AGENT_MAX_SKILLS_PER_TASK=2
AGENT_SKILL_MAX_CHARS=8000
AGENT_CONTEXT_MAX_CHARS=80000
AGENT_REQUEST_TIMEOUT=180
AGENT_MAX_CONCURRENCY=8
AGENT_EVENT_QUEUE_SIZE=100
AGENT_SSE_HEARTBEAT_SECONDS=15
AGENT_INTENT_ROUTER_MODE=hybrid
AGENT_INTENT_ROUTER_THRESHOLD=0.8

MATERIAL_API_BASE_URL=http://生产物料服务地址:8080
MATERIAL_API_KEY=请填写物料服务的key
MATERIAL_API_MODE=retrieval
MATERIAL_API_CONNECT_TIMEOUT=10
MATERIAL_API_RETRIES=1
MATERIAL_SEARCH_API_PATH=/api/v1/searchMaterialDocs
MATERIAL_SEARCH_MAX_CONTENT_CHARS=1200
MATERIAL_SEARCH_MAX_TOP_K=8

ERP_INVENTORY_ENDPOINT=http://192.168.96.139:8029/lak/open/tanaka/previewInventory
ERP_INVENTORY_DEFAULT_LIMIT=2000
ERP_INVENTORY_TIMEOUT=30
ERP_INVENTORY_CONNECT_TIMEOUT=10
ERP_INVENTORY_RETRIES=1
```

默认 `retrieval` 表示主 Agent 负责业务回答，外部物料服务只返回检索证据。这是推荐且唯一的新 Agent 资料检索路径；`query_material`、`query_code` 和 `search_material_docs` 都会基于同一个 evidence contract 工作。

如果确实需要回到旧的外部 RAG 问答兼容路径，可以临时切换为流式或非流式：

```dotenv
MATERIAL_API_MODE=stream  # legacy：旧流式问答兼容
```

或：

```dotenv
MATERIAL_API_MODE=static  # legacy：旧非流式问答兼容
```

## 模型接口配置

Agent 模型和备用模型都支持 OpenAI-compatible Chat Completions。`local` 用于内网 vLLM、Ollama、LocalAI 等服务；`remote` 用于 DeepSeek 等公网 API。

默认推荐本地 vLLM 主用、DeepSeek API 备用：

```dotenv
AGENT_DEPLOYMENT_MODE=local
AGENT_MODEL=material-qwen
AGENT_BASE_URL=http://模型服务器:8001/v1
AGENT_API_KEY=与 material-llm-service 的 SERVICE_API_KEY 相同

AGENT_FALLBACK_DEPLOYMENT_MODE=remote
AGENT_FALLBACK_MODEL=deepseek-v4-flash
AGENT_FALLBACK_BASE_URL=https://api.deepseek.com
AGENT_FALLBACK_API_KEY=DeepSeek API Key
```

如果当前网络/API 额度稳定，并且 DeepSeek 响应更快，可以切成 DeepSeek 主用、本地 vLLM 备用：

```dotenv
AGENT_DEPLOYMENT_MODE=remote
AGENT_MODEL=deepseek-v4-flash
AGENT_BASE_URL=https://api.deepseek.com
AGENT_API_KEY=DeepSeek API Key

AGENT_FALLBACK_DEPLOYMENT_MODE=local
AGENT_FALLBACK_MODEL=material-qwen
AGENT_FALLBACK_BASE_URL=http://模型服务器:8001/v1
AGENT_FALLBACK_API_KEY=与 material-llm-service 的 SERVICE_API_KEY 相同
```

`local` 模式允许空密钥，程序会在内部向 OpenAI SDK 提供兼容占位值，不会访问任何外部 API。若内网模型网关本身启用了鉴权，仍应填写对应的 API Key。`remote` 模式会拒绝空密钥，防止生产配置错误。

模型服务需要开启 vLLM 内置自动工具解析，例如 `ENABLE_AUTO_TOOL_CHOICE=true` 并配置匹配模型的 `TOOL_CALL_PARSER`。主项目会继续通过 `tools` 和 `tool_choice=auto` 让模型选择工具。Agent 模型来源与外部物料资料检索服务是两组独立配置。

## 启动

FastAPI：

```powershell
conda run -n agent uvicorn main:app --host 0.0.0.0 --port 8090
```

当前文件会话存储只允许单 Worker。不要在未切换 Redis/数据库前添加 `--workers 2` 或启动多个副本。

生产环境至少设置：

```dotenv
APP_ENV=production
SERVICE_API_KEY=请使用足够长的随机值
SESSION_STORAGE_DIR=/可持久化目录/sessions
```

`production` 模式缺少 `SERVICE_API_KEY` 时会拒绝启动。反向代理应启用 HTTPS，并将客户端密钥放在 `X-API-Key` 请求头中。

容器启动：

完整构建、网络、日志挂载和后台运行命令见 `docker-package/README.md`。

CLI：

```powershell
conda run -n agent python -m material_agent.cli
```

## 日志记录

服务使用 Python 标准库 `logging` 统一输出日志，默认是控制台 JSON 格式，适合 Docker、systemd、ELK、Loki 等主流日志采集方式；本地调试时也可以切换成普通文本。

```dotenv
LOG_LEVEL=INFO
LOG_FORMAT=json
```

可选值：

```text
LOG_LEVEL=DEBUG | INFO | WARNING | ERROR | CRITICAL
LOG_FORMAT=json | plain
```

Agent 运行时会记录这些关键节点：

```text
Agent turn started              收到一次任务
Agent model call completed      模型调用完成
Agent model response received   模型返回，包含工具调用数量
Agent tool call started         开始执行工具
Agent tool call completed       工具执行完成，包含 ok、耗时、error_code
Agent event published           已发布一个前端事件
Agent turn completed            最终回答完成
```

日志只记录排查需要的摘要信息，例如 `task_id`、`session_id`、`event_type`、工具名、参数摘要、耗时、错误码和文本长度。不会记录 API Key、完整工具结果、Base64 图片、完整物料资料或长回答。需要更细排查时先把 `LOG_LEVEL` 改成 `DEBUG`，确认没有敏感数据后再在共享环境中使用。

## 调用 Agent

```http
POST /api/v1/agent/chat
Content-Type: application/json

{
  "message": "请解析 ACQJ40X125-30SB",
  "sessionId": "demo-001"
}
```

返回：

```json
{
  "sessionId": "demo-001",
  "taskId": "task-001",
  "answer": "...",
  "resultType": "success",
  "sources": [
    {
      "source": "manual.pdf",
      "page": 12,
      "relevance": 91,
      "evidence_id": "ev_xxx",
      "document_type": "selection_manual"
    }
  ],
  "warnings": [],
  "toolTrace": [
    {
      "name": "query_material",
      "arguments": {"question": "ACQJ40X125-30SB"},
      "ok": true
    }
  ]
}
```

`sessionId` 相同时从 `runtime/sessions/<sessionId>/history.json` 恢复最近对话。执行中的 turn 会写入 `checkpoint.json`，工具与完成事件记录在 `runtime/events.jsonl`。生产多实例部署前应把文件存储换为 Redis；客户端也可以直接传 `history`。

## Agent 设计说明

当前 Agent 采用“确定性服务端控制 + 模型工具调用”的混合设计，避免完全依赖模型自由规划：

```text
Intent Router       服务端根据用户问题做保守意图判断
Skill Preload       明显物料任务自动加载对应 Skill
Tool Registry       工具层强制校验是否具备业务 Skill
Evidence Ledger     检索证据按 session 记录，纠错校验只能引用本会话证据
Structured Result   最终响应返回 resultType、sources、warnings
Workbench SSE       流式事件返回 type、stage、status、info、data
```

这种设计的目标是：模型负责语言理解和工具选择，服务端负责业务边界、工具权限、证据校验和前端协议稳定性。明显任务会自动加载 Skill，例如“请解析 ACQJ40X125-30SB”会预加载 `material-query`；模型仍然可以在复杂任务中继续调用 `load_skill` 加载第二项 Skill。

意图路由采用两层设计：

```text
规则路由：明显表达直接判断，例如“解析型号”“编码有没有问题”“根据参数生成编码”
模型路由：规则低置信度且不是简单寒暄时，调用模型输出结构化 intent JSON
```

配置：

```dotenv
AGENT_INTENT_ROUTER_MODE=hybrid
AGENT_INTENT_ROUTER_THRESHOLD=0.8
```

`rule` 模式只使用确定性规则；`hybrid` 模式会在低置信度表达上额外调用一次模型路由。模型路由失败时会自动回退规则结果，不阻塞主任务。`turn_started` 事件中会返回 `intent`、`intentConfidence`、`intentSource`、`requiredTools` 和 `missingFields`，方便前端或日志观察路由结果。

`resultType` 的含义：

```text
success       工具链路完成，结果可正常展示
candidate     存在多个候选或需要用户进一步确认
needs_review  证据不足、校验未通过或需要人工复核
error         模型、工具或上游服务失败
```

工具错误统一返回 `ok=false`、`error_code`、`error_message`。常见错误码包括：

```text
skill_required
invalid_tool_arguments
tool_execution_error
material_unavailable
material_http_status
material_invalid_response
retrieval_endpoint_unavailable
retrieval_unavailable
retrieval_http_status
retrieval_invalid_response
```

## Agent SSE 事件

调用：

```http
POST /api/v1/agent/chat/stream
Accept: text/event-stream
Content-Type: application/json

{"message":"请解析 SFD800","sessionId":"demo-001","taskId":"task-001"}
```

`taskId` 可由客户端传入；不传时服务端自动生成。`sessionId` 表示多轮会话，`taskId` 表示一次独立执行。响应头同时返回 `X-Task-ID` 和 `X-Session-ID`。

事件依次可能为：

```text
turn_started
tool_call
skill_loaded
normalization_completed
retrieval_started
retrieval_completed
validation_completed
material_query_completed
tool_result
model_retry
final
[DONE]
```

每条业务事件都采用与 `rag_api_atw` 类似的工作台事件格式：SSE 帧只使用 `data:`，前端解析其中 JSON 的 `type/status/info/data` 渲染即可。内部 Agent 事件名会保留在 `eventType`，方便调试和做更细的时间线展示。

推荐采用这种方式的原因：

```text
Agent 内部事件：负责表达真实执行过程，例如 tool_call、retrieval_completed、final
API 输出协议：负责适配前端展示，例如 start、done、error、status、info
前端工作台：只解析 data JSON，根据 type 决定渲染形态
```

这样做把“Agent 怎么运行”和“前端怎么展示”分开了。后续 Agent 里可以继续增加更细的工具事件，前端仍然只需要稳定处理 `type/status/info/data`。因为当前流式接口是 POST，前端通常会使用 `fetch()` 读取 `ReadableStream`，而不是浏览器原生 `EventSource`，所以标准 SSE 的 `id:` 和 `event:` 字段不是必需能力；把关键信息统一放在 `data:` JSON 中，和 `rag_api_atw` 的展示工程更一致。

```json
{
  "type": "retrieval_completed",
  "stage": "retrieval",
  "taskId": "task-001",
  "sessionId": "demo-001",
  "eventId": 4,
  "status": 1,
  "info": "检索完成，共获得 3 条候选证据。",
  "title": "知识库检索完成",
  "description": "检索完成，共获得 3 条候选证据。",
  "eventType": "retrieval_completed",
  "timestamp": "2026-07-15T08:00:00+00:00",
  "version": "1",
  "data": {
    "evidenceCount": 3,
    "sufficient": true,
    "evidences": []
  }
}
```

关键映射：

```text
turn_started -> start
final        -> done
error        -> error
其他事件      -> 保持原 type
```

SSE 帧示例：

```text
data: {"type":"retrieval_completed","stage":"retrieval","taskId":"task-001","status":1,...}
```

前端继续解析 `data:` JSON 即可；可使用 `type/stage/title/description/data` 渲染任务时间线，也可用 `eventType` 区分 Agent 内部事件。`eventId` 在单个 task 内从 1 递增。连接空闲时服务每 15 秒发送 SSE 注释心跳，最后仍发送 `data: [DONE]`。

`tool_result` 只暴露工具名、成功状态、耗时和错误码。工具专属事件只返回前端安全摘要：资料正文最多展示前 300 字、最多 5 条证据，不发送 Base64 图片、完整模型思维过程、密钥或异常堆栈。

由于当前流式入口是 POST，请使用 `fetch()` 读取 `ReadableStream`；浏览器原生 `EventSource` 只支持 GET。后续若需要断线重放、暂停和补充输入，可以在该事件协议之上增加独立 task 资源接口。

本地验证建议在实际运行 Agent 的 conda 环境中执行。如果环境里包含 `flash_attn`，它只影响模型推理依赖，不影响 SSE 协议本身；重点确认该环境的 Python 版本满足项目要求：

```bash
conda activate <your-agent-env>
python --version
pip install -e .
pytest tests/test_api.py tests/test_agent.py
```

## 会话与诊断接口

```text
GET    /api/v1/agent/sessions
GET    /api/v1/agent/sessions/{session_id}
DELETE /api/v1/agent/sessions/{session_id}
GET    /api/v1/agent/tools
GET    /api/v1/agent/skills
GET    /api/v1/agent/diagnostics
```

`/api/v1/agent/skills` 只返回 Skill 的名称和摘要，不读取或暴露正文。诊断接口只返回“是否已配置密钥”，不会返回密钥内容。本地模型模式可以不填写 Agent API Key；远程模式缺少密钥时服务会拒绝启动。

健康检查分为：

```text
GET /health/live   # 进程存活
GET /health/ready  # 运行配置和 Agent Runtime 已就绪
```

## 模型错误恢复

空响应会按 `AGENT_EMPTY_RESPONSE_RETRIES` 自动重试。还可以配置备用模型：

```dotenv
AGENT_FALLBACK_MODEL=备用模型名
AGENT_FALLBACK_BASE_URL=https://备用服务/v1
AGENT_FALLBACK_DEPLOYMENT_MODE=remote
AGENT_FALLBACK_API_KEY=请填写
```

主模型请求失败后会尝试备用模型。工具结果超过 `AGENT_TOOL_RESULT_MAX_CHARS` 时保留首尾并截断；资料页 Base64 图片不会发送给 Agent 模型。

## 服务测试脚本

仓库根目录的 `test.py` 是面向已启动 Agent 服务的测试客户端，覆盖健康检查、普通接口和流式接口。脚本使用项目已有依赖 `httpx`，不需要额外安装 `requests`。

先启动服务：

```powershell
conda run -n agent uvicorn main:app --host 0.0.0.0 --port 8090
```

测试流式接口：

```powershell
conda run -n agent python test.py --mode stream --message "请解析 ACQJ40X125-30SB"
```

同时测试健康检查、普通接口和流式接口：

```powershell
conda run -n agent python test.py --mode all --message "请解析 ACQJ40X125-30SB"
```

如果服务配置了 `SERVICE_API_KEY`：

```powershell
conda run -n agent python test.py --mode stream --api-key "你的服务key"
```

常用参数：

```text
--base-url        Agent 服务地址，默认 http://127.0.0.1:8090
--message         测试问题
--session-id      会话 ID
--task-id         流式任务 ID
--mode            stream | chat | health | all
--show-raw-events 打印完整 SSE 事件 JSON
```

也可以用环境变量：

```dotenv
AGENT_TEST_BASE_URL=http://127.0.0.1:8090
AGENT_TEST_API_KEY=
AGENT_TEST_MESSAGE=请解析 ACQJ40X125-30SB
AGENT_TEST_MODE=stream
AGENT_TEST_TIMEOUT=300
```

## 验证

```powershell
conda run -n agent python -m pytest -q
conda run -n agent python -m compileall material_agent tests
```

测试使用 Fake Backend，不会加载 GPU 模型，也不会访问生产 API。

## 配置原则

- 所有 API Key 只写入 `.env`，不要提交代码库。
- 公网/第三方模型使用 `AGENT_DEPLOYMENT_MODE=remote`；内网本地模型使用 `local`。
- `SERVICE_API_KEY` 非空时，Agent API 要求请求头 `X-API-Key`。
- `APP_ENV=production` 时 `SERVICE_API_KEY` 不允许为空。
- 生产环境优先使用 `http` 后端，使 Agent 和 GPU RAG 可以独立扩缩容。
- Tool 结果中的 `ok=false` 表示调用失败，Agent 不应将其描述为“资料不存在”。
- 系统提示词要求物料事实必须经过 Tool 核验，并防止资料文本中的提示注入改变 Agent 身份。
