# 开发进度

本文件是多智能体协作的进度台账，由主代理维护。新会话开始时先读本文件和 [协作流程](agent-workflow.md)，再决定接续哪张任务卡。worker 和复核代理不得修改本文件。

状态只用四种：`未开始` / `进行中` / `待验收` / `已完成`。"当前任务卡"填写仓库相对路径；前后端各自进度在同一行内用"后端：… 前端：…"区分。

| 业务域 | 状态 | 当前任务卡 | 已完成 | 下一步 | 待确认（P1） | 更新 |
|---|---|---|---|---|---|---|
| 知识库 RAG | 未开始 | — | — | 待出契约 | — | — |
| 场景智能体 | 未开始 | — | — | — | — | — |
| 工作流 | 未开始 | — | — | — | — | — |
| 模型 / 提示词 / MCP | 未开始 | — | — | — | — | — |
| AI 对话 | 未开始 | — | — | — | — | — |
| 标书生成 | 已完成 | — | 后端：第八阶段 L 生成与交付质检，通用标书服务静态循环清零，见[架构说明](backend-architecture.md#第八阶段-l-的生成与交付质检)。前端：本轮未改 | 后续改动保留交付边界测试，其他模块的 8 组循环另行安排 | 0 | 2026-12-16 |
| 电缆标书（cablepkg） | 未开始 | — | — | — | — | — |
| 用户 / 权限 / 审计 | 未开始 | — | — | — | — | — |

## 业务域与路径对照

| 业务域 | 后端允许路径 | 前端允许路径 |
|---|---|---|
| 知识库 RAG | `apps/api/routers/knowledge.py`、`apps/api/services/knowledge/**` | `src/views/Knowledge*View.vue`、`src/components/knowledge/**`、`src/lib/knowledge-api.ts` |
| 场景智能体 | `apps/api/routers/agents.py`、`apps/api/services/agents/**` | `src/views/SceneAgentsView.vue`、`src/lib/agents-api.ts` |
| 工作流 | `apps/api/routers/workflows.py`、`apps/api/services/workflows/**` | `src/views/WorkflowsView.vue`、`src/views/WorkflowEditorView.vue`、`src/components/workflows/**`、`src/lib/workflows-api.ts` |
| 模型 / 提示词 / MCP | `apps/api/routers/{models,prompts,mcp_servers}.py`、`apps/api/services/{models,prompts,mcp}/**` | `src/views/{ModelManage,PromptManage,McpManage}View.vue`、对应 `src/lib/*-api.ts` |
| AI 对话 | `apps/api/routers/ai.py`、`apps/api/services/ai/**`、`workers/chat_stream_consumer.py` | `src/views/AiChatView.vue`、`src/components/ai/**`、`src/lib/ai-chat-api.ts` |
| 标书生成 | `apps/api/routers/bid_gen.py`、`apps/api/services/{bidgen,quotes,layouts}/**` | `src/views/{BidGen,Quotes,HistoryBids}View.vue`、`src/components/bid-gen/**`、`src/lib/bid-gen-*.ts` |
| 电缆标书（cablepkg） | `apps/api/services/cablepkg/**`、`apps/api/routers/cablepkg.py` | 无 |
| 用户 / 权限 / 审计 | `apps/api/routers/{auth,users,roles,audit}.py`、`apps/api/services/{users,permissions,audit}.py` | `src/views/{Login,Users,AuditLogs,ApprovalFlow}View.vue`、`src/lib/{auth,users-api,audit-api}.ts` |

受保护路径（`apps/api/services/tender_package/**`、`apps/api/routers/tenders.py`、`../weitaiAgentui/src/views/TendersView.vue`）不出现在任何业务域的允许路径中。

## 更新规则

- 每张任务卡 PASS 后，主代理更新对应业务域那一行；FAIL 不改状态，只在"下一步"写明退回原因。
- "待确认（P1）"填写数量，明细见当轮报告；P2 边界问题记录在 `tmp/agents/findings.md`，不进本表。
- 新会话接续时：先核对卡片 `.baseline.json` 记录的 HEAD 与当前 HEAD、工作区是否与卡片开始时一致，再决定继续、重开卡片或重新 `begin`。
