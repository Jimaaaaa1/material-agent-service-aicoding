# Material Agent 改造实施计划

## 1. 目标与边界

目标是在不影响现有物料 RAG 生产服务的前提下，增加一个可独立部署的 Agent 编排层。

本轮必须满足：

- 原物料项目作为独立 API 服务承载检索和模型依赖，Agent 不再直接导入其 Python 代码。
- 物料解析、编码生成、字符规范化、纯检索和纠错结果校验注册为具名 Tool。
- 业务规则拆分为 BOM 审批、纠错、查询、编码生成和资料检索五个 Skill，并按需加载全文。
- Agent 模型走 OpenAI-compatible API；远程模式通过环境变量接收密钥，内网本地模式允许无密钥运行。
- 物料 Tool 统一通过 HTTP 调用外部资料检索 evidence contract。
- 无 API Key、无 GPU 时仍可执行离线单元测试。

本轮已加入文件持久会话、checkpoint、带 taskId/eventId/title/description 的 Agent SSE 运行事件、纯检索 Tool 和按会话证据校验。暂不包含：Redis、MCP、逐 token 输出、后台管理界面、SSE 断线重放。

## 2. 交付结构

```text
material-agent-service/
├── material_agent/
│   ├── agent.py              # tool-calling 循环与会话
│   ├── api.py                # FastAPI 入口
│   ├── cli.py                # 本地命令行入口
│   ├── config.py             # 环境变量配置
│   ├── prompts.py            # 物料专属系统提示词
│   ├── schemas.py            # API 与 Tool 结果模型
│   ├── sessions.py           # 文件会话、checkpoint、runtime events
│   ├── skills.py             # Skill 摘要发现与正文延迟加载
│   ├── resources/skills/     # 五个随 Wheel 打包的业务 Skill
│   └── tools/
│       ├── base.py           # Tool 协议、运行上下文与注册表
│       ├── evidence.py       # 规范化、纯检索、证据账本与结果校验
│       ├── material.py       # query_material/query_code 的 evidence 适配层
│       └── skill.py          # load_skill Tool 与前端加载事件
├── tests/
├── Dockerfile
├── .env.example
└── README.md
```

## 3. 请求生命周期

1. 客户端提交 `message`、可选 `sessionId/history`。
2. Agent 加载最近会话和 Skill 摘要目录，不预读 Skill 正文。
3. Agent 模型按意图调用 `load_skill` 加载最多两个相关 Skill；注册表拒绝未加载规范的业务 Tool。
4. Agent 模型按照已加载规范判断工具链：
   - 编码纠错/可疑字符 → `normalize_material_code` → `search_material_docs` → `validate_code_result`；
   - 已有编码/参数查询 → `query_material`；
   - 按参数生成编码 → `query_code`；
   - 关键参数不足 → 不调用工具，向用户追问；
   - 普通问候 → 直接回答。
5. Tool 统一通过 HTTP 调用外部资料检索服务：
   - `retrieval`：调用 `/api/v1/searchMaterialDocs` 获取 evidence；
   - `static/stream`：仅作为旧 `/api/v1/queryMaterial*` 问答接口兼容路径。
6. 纯检索结果被归一化为带 evidenceId 的结构化证据，并按 sessionId 写入有界内存账本。
7. 校验器拒绝跨会话或不存在的 evidenceId；证据不足时结果降级为 `needs_review`。
8. Agent 读取 Tool JSON，形成带来源的最终答案。
9. 会话原子落盘并清理 checkpoint；SSE 中每条事件携带递增 eventId、taskId、title、description 和安全 data 摘要，普通接口返回 `answer`、`sessionId`、`taskId` 和不含敏感结果的 `toolTrace`。

## 4. 配置矩阵

| 场景 | Agent 模型配置 | Tool 后端 | 用途 |
|---|---|---|---|
| 当前推荐 | `remote` 云端 API（必须有 Key） | `http + retrieval` | Agent 基于 evidence 生成最终回答 |
| 内网模型 | `local` OpenAI-compatible URL（Key 可空） | `http + retrieval` | 数据不出内网 |
| 单机联调 | 任一 Agent API | `http + retrieval` | 指向本机启动的资料检索 API |
| 非流式旧服务 | 任一 | `http + static` | 兼容旧接口 |

Agent 模型的“本地”仍通过 OpenAI-compatible 协议接入，例如 vLLM；物料资料检索不再走 Python 直连，统一作为独立 HTTP API 服务。

## 5. 上线步骤

### 阶段 A：离线验收

1. 在 conda `agent` 环境安装 `requirements-dev.txt`。
2. 执行 pytest 与 compileall。
3. 复制 `.env.example` 为 `.env`；远程模式填写 Agent API Key，本地模式配置内网 URL。
4. 使用 Fake/测试物料 API 验证超时、401、500、空响应。

验收标准：测试全绿；没有 `.env` 或真实密钥进入仓库；不加载 GPU 模型。

### 阶段 B：联调环境

1. 指向测试物料资料检索 API，保持 `MATERIAL_API_MODE=retrieval`，统一通过 `/api/v1/searchMaterialDocs` 获取 evidence。
2. 用现有 RHR/QA 样本构造三类测试：解析、生成、追问。
3. 对比旧接口与 Agent 最终结论、引用来源和 P95 延迟；旧 `/api/v1/queryMaterial*` 只作为回滚基线。
4. 检查模型是否稳定产生标准 tool call；不稳定时更换支持工具调用的模型或增加兼容解析层。

验收标准：工具选择正确率达到约定阈值；Agent 不凭空回答物料事实；服务错误不会被说成“物料不存在”。

### 阶段 C：灰度生产

1. Agent 使用独立端口/容器，不替换原物料 API。
2. 仅将内部测试账号或少量流量切到 Agent。
3. 记录请求 ID、Tool 名称、耗时、状态码和模型 token；日志不记录 API Key。
4. 连续观察错误率、超时率、GPU RAG 负载和引用命中。

验收标准：旧接口保持可用；Agent 异常不会拖垮物料服务；达到 SLA 后再扩大流量。

### 阶段 D：能力拆分（Agent 侧已完成）

1. Agent 已注册 `normalize_material_code`、`search_material_docs` 和 `validate_code_result`。
2. HTTP 部署只要求物料项目提供 `/api/v1/searchMaterialDocs` 薄接口；缺失时 Agent 明确返回 `retrieval_endpoint_unavailable`。
3. 本地直连 `material_ai_project` 的路径已移除；原物料项目应作为独立 API 服务部署。
4. 编码纠错已形成“字符规范化 → 检索规则 → 证据分析 → 会话证据校验”的可审计链路。
5. 五个 Skill 已采用“启动只读摘要、任务按需加载正文”的渐进式披露方式；`skill_loaded` 事件可直接用于前端任务时间线。
6. 多实例部署时将当前文件会话和内存证据账本替换为 Redis，并增加请求取消、限流和分布式追踪。

## 6. 回滚方案

- Agent 是独立入口，回滚只需把前端/网关流量切回原 `/api/v1/queryMaterialStream`。
- 不删除原服务、不修改向量库、不迁移 GPU 模型，因此无需数据回滚。
- 若 Agent 模型 API 故障，可停止 Agent 实例，原物料服务继续工作。
- 若 HTTP Tool 不稳定，可在同机临时切到 `local`；切换前需确认该进程具备完整 GPU 环境和足够显存。

## 7. 后续风险清单

- 当前文件会话适合单实例；多实例仍需要 Redis 或数据库。
- 上游 Qwen/兼容 API 必须真实支持 tool calling。
- 原静态物料接口包含固定 PDF 路径，优先使用当前流式接口。
- 原项目配置中存在硬编码密钥，正式部署前必须轮换并迁移到环境变量。
- 原本地流式实现仍可能阻塞事件循环，应在物料项目下一轮单独修复与压测。
