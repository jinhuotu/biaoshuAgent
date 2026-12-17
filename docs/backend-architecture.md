# 后端阅读与改造指南

从一个操作入手，先确认走哪条路径，再看谁能修改状态。本文对应 2026-12-14 工作区，路由前缀以运行环境的 `api_prefix` 为准。

## 先找入口

[main.py](../apps/api/main.py) 启动 Uvicorn，[app.py](../apps/api/app.py) 组装 FastAPI、鉴权、操作日志、异常处理和路由。[deps.py](../apps/api/deps.py) 提供用户及数据库依赖。共享配置在 [common/config.py](../packages/common/config.py)，会话在 [db/session.py](../packages/db/session.py)，表定义在 [db/models](../packages/db/models/)。

| 要排查的现象 | 从哪里看 | 再跟到哪里 |
|---|---|---|
| 登录、角色与可用菜单 | [auth](../apps/api/routers/auth.py)、[users](../apps/api/routers/users.py)、[roles](../apps/api/routers/roles.py) | [鉴权中间件](../apps/api/middleware/) → [菜单判断](../apps/api/services/menus.py)。公司资料还要核对资源范围 |
| 聊天发出后无内容、断流或历史缺失 | [ai_chat](../apps/api/routers/ai.py) | [流式事件与锁](../apps/api/services/ai/chat_stream.py) → [本轮上下文](../apps/api/services/ai/chat_context.py) → [MCP 工具循环](../apps/api/services/mcp/runtime.py) → [热上下文](../apps/api/services/ai/memory.py)和[归档消费者](../workers/chat_stream_consumer.py) |
| 上传后一直在解析、可见但检索不到 | [knowledge 路由](../apps/api/routers/knowledge.py) | [任务队列](../apps/api/services/knowledge/queue.py) → [文档入库](../apps/api/services/knowledge/ingest.py) → [解析](../apps/api/services/knowledge/parsers.py)、[向量存储](../apps/api/services/knowledge/qdrant_store.py)、[检索过滤](../apps/api/services/knowledge/retrieval.py) |
| 工作流走错分支、输出不完整 | [workflows 路由](../apps/api/routers/workflows.py) | [runner](../apps/api/services/workflows/runner.py) 选边、推送事件，[nodes](../apps/api/services/workflows/nodes.py) 执行节点，[RunJournal](../apps/api/services/workflows/run_state.py) 提交运行和步骤状态 |
| 布局尺寸、排布或图纸异常 | [layouts 路由](../apps/api/routers/layouts.py)、[工作流节点](../apps/api/services/workflows/nodes.py) | [v2 生成步骤](../apps/api/services/layouts/v2/pipeline.py) → [排布](../apps/api/services/layouts/pack.py)、[校验](../apps/api/services/layouts/check.py)、[渲染](../apps/api/services/layouts/render.py) |
| 报价导入、核算与导出不一致 | [quotes 路由](../apps/api/routers/quotes.py) | [导入](../apps/api/services/quotes/ingest/pipeline.py) → [成本](../apps/api/services/quotes/costing.py) → [质量检查](../apps/api/services/quotes/quality.py) → [Excel](../apps/api/services/quotes/excel.py)与[记录](../apps/api/services/quotes/records.py) |
| 更换智能体、模型、提示词、工具后未生效 | [智能体配置](../apps/api/services/agents/)、[模型配置](../apps/api/services/models/)、[提示词配置](../apps/api/services/prompts/) | 对比聊天入口选中的模型和提示词、[MCP 服务配置](../apps/api/services/mcp/servers.py)及[实际连接](../apps/api/services/mcp/client.py) |

**注意进程边界。** 知识库任务在 API 的生命周期中启动处理器，由数据库队列协调。聊天归档另有 [Worker 入口](../workers/stream_consumer_main.py)，消费 Redis Stream 并写入数据库。排查积压时先分清队列，查看对应进程和任务状态。

## 身份校验和权限判断

收到 401 时先看令牌和账号状态。已登录但收到 403 时，按角色、菜单和具体资源逐层核对。知识库对完全不可见的资源也可能返回 404。

| 问题 | 入口 | 判断依据 |
|---|---|---|
| 谁在发起请求 | [JWT 中间件](../apps/api/middleware/auth.py) 和 [authentication.py](../apps/api/authentication.py) | 先读取 Bearer，再尝试 `X-Access-Token`。只有原有资料文件和知识库原件路径支持查询参数。校验成功后将用户名存入 `request.state.jwt_sub` |
| 账号现在是否有效 | [deps.get_current_user](../apps/api/deps.py) 和 [users.find_user_by_username](../apps/api/services/users.py) | 复用已校验的用户名，独立挂载路由时执行同一套校验。按用户名加载账号和角色，拒绝不存在或已停用的账号。刷新入口只接受 refresh 令牌，沿用原有无数据库查询的换发流程 |
| 是否可以管理系统或审批 | [permissions.py](../apps/api/services/permissions.py) 和 [approval_flow.py](../apps/api/services/approval_flow.py) | 超级管理员标识或精确的 `admin` 角色可获得管理权限。修改审批流程只认超级管理员标识。普通管理员审批指定角色的步骤仍要具备对应角色 |
| 哪些菜单可见 | [menu_policy.py](../apps/api/services/menu_policy.py) 和 [menus.py](../apps/api/services/menus.py) | 前者只根据已加载的角色计算菜单，后者在登录和获取个人信息时结合旧资料库管理权、公司资料范围决定是否展示资料库入口。具体资源仍需单独授权 |
| 谁能读写报价 | [quotes/access.py](../apps/api/services/quotes/access.py) | 造价、预算、报价共用一组入口权限。访问单条记录时核对归属，解锁要求管理员。兼容旧调用的 `admin` 参数不能提升权限。报价模式按用户角色过滤明细成本与成本汇总，造价和预算保持原有展示规则 |

新增服务直接引用 `api.services.permissions` 和 `api.services.menu_policy`。HTTP 层使用 `CurrentUser`、`AdminUser`、`SuperuserUser` 即可。旧的 `api.deps.user_is_admin` 和 `api.services.menus.user_is_admin` 均指向同一份实现。

运行 `python -m pytest tests/core/test_authentication.py tests/core/test_permissions.py -q` 可验证实际 JWT、用户角色加载、菜单与资料库权限、跨用户访问和已锁定报价的处理。

## 公共异常、请求编号与日志

遇到接口报错，先取响应头 `X-Request-ID`，再到当日 `weitai-agent.YYYY-MM-DD.log` 按 `request_id` 查找。浏览器可以跨域读取该响应头。[请求诊断中间件](../apps/api/diagnostics.py) 接受单个 1 到 64 位的编号，首位为英文字母或数字，其余还允许点、下划线和短横线。缺失、重复或不合规时会生成新编号。编号只用于排查，不能作为用户身份凭据。

| 场景 | 对外行为 |
|---|---|
| 可预期的业务错误 | 抛出 `AppError`，保留指定的 HTTP 状态和业务码，返回 `code`、`msg`、`data`。滑动窗口限流返回 HTTP 429，业务码从 `40300` 改为 `42900` |
| 框架或路由抛出 `HTTPException` | 按[错误码表](../packages/common/errors.py)补充业务码，保留脱敏后的 `detail` 和 `Allow`、`Retry-After` 等响应头 |
| 参数校验失败 | 返回 HTTP 422，只取字段位置和错误说明，省略原始输入和校验上下文 |
| 未预期异常 | 发出响应头之前返回 500 和同一请求编号，堆栈留在服务端。响应已经开始时向上传播异常，避免向 SSE 流追加第二个 HTTP 响应 |

[配置](../packages/common/config.py)在源码环境读取仓库根目录的 `.env`，进程环境变量优先。路由、鉴权和操作审计共用 `API_PREFIX`。API 和聊天归档 Worker 的 `LOG_LEVEL` 可选 `DEBUG`、`INFO`、`WARNING`、`ERROR`、`CRITICAL`。留空时根据 `DEBUG` 选择调试或信息级别。修改配置后重启对应进程。

[日志格式器](../packages/common/logging.py)在参数和异常堆栈格式化后执行[脱敏](../packages/common/redaction.py)，覆盖常见凭据字段、认证头和带密码的连接地址。数据库引擎隐藏绑定参数。新增日志只记录排查所需的字段，避免直接记录请求体、原始凭据或 `settings.model_dump()`。配置对象的打印保护不会改变序列化结果。

运行 `python -m pytest tests/core/test_api_diagnostics.py -q` 可复核请求编号隔离、异常响应、流式中断、配置优先级和日志脱敏。

## 数据库会话与事务由谁结束

从 [db/session.py](../packages/db/session.py) 选择入口。一个会话只供一个执行流程使用，并发任务各自创建会话。

| 使用场景 | 入口 | 提交与清理 |
|---|---|---|
| HTTP 请求、SSE 对话 | [DbSession](../apps/api/deps.py) → `get_db` | 同一请求共享会话。业务代码显式提交，正常退出丢弃未提交修改。异常或取消时回滚当前事务并关闭会话，之前已提交的检查点保留 |
| 独立任务自行安排多个提交点 | `session_scope()` | 只管理会话寿命。获取新主键可用 `flush()`，需要其他任务可见时再提交 |
| 独立的一次写入 | `transaction_scope()` | 新建会话，代码块成功退出时提交活动事务。执行或提交失败均回滚。块内避免手动提交 |
| 参与调用方的事务 | 接收已有 `db` | 由事务拥有者提交、回滚和关闭。例如 `purge_expired_logs(db)` 只执行删除，省略参数时才独立提交 |

**长时间等待前先检查连接。** [只读阶段跟踪](../packages/db/read_phase.py) 仅用于请求会话。模型生成、MCP 调用和失败登录的独立审计前，`release_read_connection` 可以结束只执行了普通查询的隐式事务。项目设置 `expire_on_commit=False`，已加载的对象仍能使用。显式事务、嵌套事务、加锁查询、原生 SQL、已执行写入或待写对象均保留给业务处理。仅检查 `db.dirty` 会漏掉已经 `flush` 的写入。

**失败时先回滚，再决定是否写入状态。** [MCP 健康检查与工具刷新](../apps/api/services/mcp/servers.py) 等待远端返回后再锁定记录，复核连接参数，将工具和成功时间一起提交。失败时先撤销整次替换，再用新事务记录错误。若连接配置已更换，丢弃旧探测结果并返回 409。[审计写入](../apps/api/services/audit.py) 与过期清理分别提交，写入触发的清理每进程每分钟最多一次，启动和定时清理仍按原计划执行。

运行 `python -m pytest tests/core/test_db_sessions.py -q`。这些用例用独立 SQLite 文件和单连接池检查事务落盘、回滚、断线及连接归还。MySQL 并发行锁需要在 MySQL 环境单独验证。

## 公共模型调用如何选配置、发请求和处理失败

从 [runtime.py](../apps/api/services/models/runtime.py) 看模型选择。对话按显式指定、当前模式激活、首个启用的顺序按需查询。需要读图时优先寻找视觉模型，找不到才沿用首个可用的非文生图候选。指定 ID 已不存在时允许继续查找，查询服务报错则向上传递。向量模型使用管理表中用于知识库的配置和超时。

| 现象 | 排查位置 | 处理规则 |
|---|---|---|
| 请求超时或重复 | [transport.py](../apps/api/services/models/transport.py) | 建连超时或建连失败最多重试两次，间隔 0.5 秒、1 秒。等待连接池、读写超时、取消均不重放。业务层另设的重试要在调用方检查 |
| 流式回答中断或没有正文 | [llm.py](../apps/api/services/ai/llm.py) | SSE 需要 `[DONE]` 或 `finish_reason`。损坏、报错或提前断开的流返回 502。`complete` 仅在正常结束且结果为空时保留原输出格式改用一次非流式补全 |
| 工具参数缺失 | [llm.py](../apps/api/services/ai/llm.py) → [MCP 工具循环](../apps/api/services/mcp/runtime.py) | 标准工具调用接受对象或表示对象的 JSON 字符串，缺省参数按空对象处理。非法参数在进入工具循环前报错。内联 DSML/XML 仍由 [tool_call_text.py](../apps/api/services/ai/tool_call_text.py) 解析 |
| 向量顺序异常、缓存未命中 | [embeddings.py](../apps/api/services/knowledge/embeddings.py) → [redis_tools.py](../packages/common/redis_tools.py) | 按实际发送的文本去重，校验响应条数、索引、数值和维度后恢复输入顺序。缓存损坏仅重算对应文本，写缓存失败仍返回本次结果 |

向量缓存按服务地址、配置 ID、模型名和请求维度隔离。旧键按原过期时间淘汰，切换后首次查询可能增加模型调用。若整批新向量维度与配置不同，沿用网关实际维度并跳过写缓存。若与已命中的向量或其他批次维度冲突，则拒绝合并。

本地验证可运行 `python -m pytest tests/core/test_model_services.py tests/tenders/integrations/test_model_connect_retry.py -q`。这些用例使用模拟的 HTTP 和 Redis，覆盖请求次数、参数、缓存顺序和异常返回。

## AI 对话如何从提问走到归档

从 [ai_chat](../apps/api/routers/ai.py) 进入。限流、智能体配置、知识库访问权限、输入与会话归属在开启 SSE 前检查。普通对话复用预检得到的模型客户端。自动知识模式遇到需要澄清的问题时可以直接回复提示。

| 环节 | 主要入口 | 排查重点 |
| --- | --- | --- |
| 获取本轮历史 | [ChatTurn.prepare](../apps/api/services/ai/chat_context.py) | 在会话锁内取得热窗口。自动选库使用提问之前的历史。保存本轮问题后再检索，避免把本轮问题重复加入上下文 |
| 选择知识范围 | [resolve_knowledge_route](../apps/api/services/ai/knowledge_routing.py) 与 `_retrieve` | 自动模式仅向模型提供本轮有权限的证据和必要的追问上下文，禁用工具。手选资料库可附原件。纯图片的默认说明不参与检索 |
| 推送事件 | [chat_events](../apps/api/services/ai/chat_stream.py) | 先发 `refs`，随后透传 `delta` 和 `tool`。单次工具调用错误可以继续处理。顶层 `error` 结束本轮，不再发 `done` |
| 保存答复 | `ChatTurn.save_answer` → [append_hot_and_enqueue](../apps/api/services/ai/memory.py) | `__final__` 只在后端消费。模型必须返回完整正文。知识库直接提示可单独保存。入队与会话元数据更新完成后才发 `done`，MySQL 消息归档由 Worker 异步完成 |
| 中途断开 | `_session_scope` 与 [session_lock](../packages/common/redis_tools.py) | SSE 处理断线取消，发送时中断由响应结束后的关闭动作兜底。取消续租并按请求令牌解锁。等待锁时被取消的请求不会删除其他请求的锁。显式停止接口仍会按会话 ID 强制解锁 |

若遇到“有提问、无回答”，先核对客户端是否取消、模型是否返回完整结果，再检查 Redis 热窗口、归档队列和消费者。用户消息会在生成前写入，取消时已发送的文本片段不会作为完整答复写入。排查存储故障时要分别检查 Redis 写入和会话表更新。

定向测试运行 `python -m pytest tests/chat -q`。重点查看[流式事件与断线](../tests/chat/test_chat_stream.py)、[知识库路由](../tests/chat/test_chat_knowledge_routing.py)和[图片处理](../tests/chat/test_chat_images.py)。

## MCP 工具调用与子进程回收

[对话工具循环](../apps/api/services/mcp/runtime.py) 为一轮对话创建一个 [McpSessionPool](../apps/api/services/mcp/pool.py)，在生成器的 `finally` 中关闭。没有可用工具时直接走普通模型对话。[服务层](../apps/api/services/mcp/servers.py) 仍负责检查服务和工具是否启用。管理端刷新、健康检查及不带连接池的调用各自使用一次性会话。

1. 同一轮按服务 ID 复用连接，并发首调共享握手。不同服务、不同轮次各自建立连接。[客户端](../apps/api/services/mcp/client.py) 适配 stdio、SSE 和 Streamable HTTP，三者共用初始化和退出顺序。
2. [ManagedSession](../apps/api/services/mcp/session.py) 让同一个异步任务进入和退出 SDK 上下文。这样即便前端断开后由另一任务关闭生成器，AnyIO 仍在原任务中退出取消范围。
3. 等待连接和执行工具共用本次超时。工具返回 `isError` 时保留连接。超时、调用异常或取消时停止借出该连接，等已开始的其他调用结束后释放。新的调用可以重新建连，失败的请求不会自动重放。
4. 关闭池时同时通知各连接，当前请求最多等待 250 毫秒。剩余清理由原任务继续执行，空闲会话清理超过 6 秒会记录告警并请求取消。子进程管道和进程树由 MCP SDK 负责回收。[MCP 路由的生命周期钩子](../apps/api/routers/mcp_servers.py) 在 API 停机时集中等待本事件循环的剩余会话。

运行 `python -m pytest tests/core/test_mcp_sessions.py -q` 可复查断线、并发、停机和进程回收。stdio 测试使用本地 Python 服务。Windows 下虚拟环境启动器和工具脚本可能有不同的 PID，测试分别核对启动器退出码与脚本进程状态。SSE 和 Streamable HTTP 使用替身，无需外部服务。

## 工作流如何选边和记录状态

从 [workflows_run](../apps/api/routers/workflows.py) 进入。[prepare_run](../apps/api/services/workflows/runner.py) 在建立 SSE 前确定版本、校验图和会话归属。带会话或 `trigger=chat` 的请求只用已发布版本。试运行可以显式选草稿。直接调用服务仍可迭代 `run_workflow`。

| 环节 | 代码入口 | 排查重点 |
| --- | --- | --- |
| 初始化 | [run_context.initial_state](../apps/api/services/workflows/run_context.py) | 先创建 `pending` 记录，再处理附件、历史布局和模型偏好。初始化成功后转为 `running`。带会话的请求与普通对话共用互斥锁和续租机制 |
| 选择路径 | [runner._path](../apps/api/services/workflows/runner.py) | 按原顺序索引出边。普通节点取第一条，条件节点执行后按 `lastCondition` 选择 yes/no 分支。只检查命中的路径，循环或超过 48 步时停止 |
| 执行节点 | [nodes.iter_agent_node](../apps/api/services/workflows/nodes.py) 与 `execute_node` | 智能体透传 `delta` 和 `tool`。工具结果可供 `toolFailed` 条件判断。模型顶层 `error` 或缺少 `__final__` 时停止，不再执行后续节点 |
| 保存状态 | [RunJournal](../apps/api/services/workflows/run_state.py) | 步骤提交后才发 `step_start`、`step_end`。运行提交成功后才发 `done`。失败先回滚，再一起更新运行和仍在执行的步骤。失败快照保留上一步成功的数据，不含失败节点的临时修改 |
| 中断和重试 | [响应关闭](../apps/api/routers/workflows.py) 与 `_stream_run` | 客户端断开时关闭上游并将未完成记录标为 `failed`。若数据库也无法写入，需按 `runId` 核对日志与记录。重新请求会创建新的运行，从起点执行。重试前先核对工具产生的文件、外部写入和会话消息，这些操作无法随数据库事务一起回滚 |

定向测试运行 `python -m pytest tests/core/test_workflow_graph.py tests/core/test_workflow_runner.py -q`。[执行回归](../tests/core/test_workflow_runner.py) 从独立数据库会话读取结果，并验证分支、流式错误、断线、回滚和重新运行。

## 知识库从上传到检索

先核对 [knowledge 路由](../apps/api/routers/knowledge.py) 请求中的库 ID 和 [access](../apps/api/services/knowledge/access.py) 返回的可用范围，再按文档 ID 与任务 ID 查记录。上传接口返回的 `taskId` 表示已入队，检索是否可用还要检查文档状态、审核、分块数和错误信息。

| 环节 | 入口与行为 |
| --- | --- |
| 保存文件 | [ingest_upload 与 _register_upload](../apps/api/services/knowledge/ingest.py) 校验类型、按内容去重，文档与任务同一次提交。图纸附件直接就绪。TXT 新原件采用 `{id}.original.txt`，缓存仍是 `{id}.txt`。旧版同路径 TXT 直接读取，不用缓存覆盖原件 |
| 强制覆盖 | 预检只记录同名或同 URL 的旧 ID。新版保存后由 `finalize_replacements` 清理旧版。文件以成功入队为界，后台解析失败时需要重试新版。相同内容命中去重时保留原记录 |
| 后台执行 | [queue._claim_next 与 _run_claimed](../apps/api/services/knowledge/queue.py) 先争取排队任务，再交给 `process_document`。普通文件使用解析器，视频先语音转写。执行和巡检使用相同的超时规则。启动时未超时的运行任务重新排队，超时或缺少任务的解析记录标为失败 |
| 分块与索引 | [chunking](../apps/api/services/knowledge/chunking.py) 处理正文，视频分块与时间戳同步过滤。生成向量后先核对数量和非空条件，再替换旧向量。强制重解析优先使用原件，补索引可复用已提取的正文 |
| 召回与引用 | [retrieval](../apps/api/services/knowledge/retrieval.py) 合并关键词和向量命中，用数据库复核所属库、文档状态、审核与跳过标签。相邻分块限于已命中的文档。案例按命中顺序合并，同库且审核通过的图纸才可作为附件 |

**排查状态不一致时**，先看 `errorMsg`。解析或模型失败会将任务和文档一起标记为 `failed`。向量库暂不可用时，任务可以是 `succeeded`，正文仍可预览，文档为 `ready` 且分块数为 0，并提示“待向量化”。恢复后可通过列表补索引或重新索引。图纸和明确跳过检索的资料也可能为 0 块。数据库、文件系统和向量库没有跨系统事务，存储故障后需分别核对。

定向测试运行 `python -m pytest tests/knowledge tests/tenders/company_library/test_library_delete_vector_failure.py -q`。重点查看[入库与检索回归](../tests/knowledge/test_ingest_pipeline.py)、[审核和任务管理](../tests/knowledge/test_kb_review_queue.py)。

## 知识库、报价和标书如何共用文档规则

知识库和报价都可直接读取 [document_rules](../apps/api/services/document_rules) 的识别结果。共享代码不加载业务服务或数据库。标书仍可按需使用报价和知识库，报价仍通过知识库服务读取可访问的资料。

| 问题 | 共享入口 | 业务端保留的职责 |
| --- | --- | --- |
| 正文中谁是投标人 | [bidder](../apps/api/services/document_rules/bidder.py) 提取已填写主体，按信用代码或名称比对 | 知识库决定入库、检索和标签过滤，标书处理落款及修复 |
| 用户要找哪种资料 | [materials](../apps/api/services/document_rules/materials.py) 清洗标题，识别资料类别 | 知识库清洗检索词并排序，标书处理附件要求、目录匹配和占位符 |
| 表头和金额如何识别 | [quote_headers](../apps/api/services/document_rules/quote_headers.py) 识别列角色，[quote_sheet](../apps/api/services/document_rules/quote_sheet.py) 读取清单、金额及来源项目 | 报价标记价格候选、保留原文证据，标书校验项目归属、调价和排版 |

新调用方直接使用上述入口。已有标书调用方仍可按原路径导入。读取报价记录时，由报价服务校验归属，再用 [load_quote_lines](../apps/api/services/quotes/schema.py) 还原有效行，标书无需导入记录服务的私有函数。

## 标书生成有多条路径

同样叫“生成”，实际的输入、写入器和保存位置不同。先查请求路径和任务模式，避免在没有经过的模块里打断点。图中省略了权限检查和失败分支。

```mermaid
flowchart TD
    A["通用标书 /tenders/generate"] --> R["records 创建草稿"]
    R --> P["records.prepare_and_generate"]
    W["工作台项目生成"] --> P
    F["融合正式生成，已确认模板和资料"] --> P
    P -->|普通生成| G["generate_bid 或 generate_pair"]
    P -->|confirmed_batch| C["ConfirmedBatch.assemble"]
    G --> D["VolumeDocument 写入与终检"]
    B["普通 /bid-gen 任务"] --> S["BidGenService.generate"]
    S --> H["task_bridge.register_result"]
    C -->|融合正式结果| H
    T["/tender-package"] --> K["PackageStore 和向导状态"]
```

### 通用标书与工作台

1. [通用路由](../apps/api/routers/tenders.py) 的 `/parse-invitation` 进入 [extract.parse_invitation](../apps/api/services/tenders/extract.py)。抽取文本、模型分块、本地结构解析和字段补充要分开排查。格式章识别可继续查看 [pdf_format](../apps/api/services/tenders/pdf_format.py) 与 [slice_rules](../apps/api/services/tenders/slice_rules.py)。
2. 正式调用 `/generate` 时，[records.py](../apps/api/services/tenders/records.py) 的 `create_record_from_generate` 负责流程入口，`_generate_for_record` 处理演示开关与公司范围，`prepare_and_generate` 负责校验、资料匹配、草稿准备和分卷。演示路径可能直接返回预置文件。
3. [技术工作台](../apps/api/routers/tender_workbench.py) 先按用户、项目和修订号取状态，检查原件与附件后，将 `saved_chapters_only=True` 和本项目附件传给相同的准备函数。生成后更新工作台项目的 output，不能假定它也走通用的草稿创建步骤。
4. 通用生成返回后，`_create_record_from_generate` 创建 `TenderRecord` 草稿并提交，再调度归档。排查“文件存在但记录看不见”时，分开核对文件、草稿状态、下载定稿和数据库提交。

### 普通任务与融合任务

- [bid_gen 路由](../apps/api/routers/bid_gen.py) 调用 [BidGenService.create_task](../apps/api/services/bidgen/service.py)。归档入口在 [archive.py](../apps/api/services/bidgen/archive.py)，解析入口在 [tender_parser.py](../apps/api/services/bidgen/tender_parser.py)。任务状态为 `<storage_root>/bidgen/tasks/<user>/<task>/state.json`，保存时先写暂存文件再替换。
- 普通任务由 `BidGenService.generate` 组织 [章节组合](../apps/api/services/bidgen/composer.py)、[Word 渲染](../apps/api/services/bidgen/word_writer.py)、评分检查、风险报告和 ZIP。它有自己的组合及写入过程，改通用卷的排版未必影响这条路径。
- 融合路径先经 [fusion](../apps/api/services/bidgen/fusion.py) 准备模板和资料。正式生成会校验问题列表与确认令牌。带 `confirmed_batch` 的请求在 `prepare_and_generate` 顶部提前返回，走 [ConfirmedBatch.assemble](../apps/api/services/tenders/confirmed_form.py)，不会继续执行普通单卷组装。
- [task_bridge.register_result](../apps/api/services/bidgen/task_bridge.py) 将产物快照和工作记录关联。它在提交失败时回滚并清理本次快照，提交成功后清理旧快照。任务 JSON、输出文件和记录表是三处不同的状态，重试前应逐一核对。

### 任务登记与失败恢复

[task_bridge.py](../apps/api/services/bidgen/task_bridge.py) 负责检查归属、选取卷别和提交工作记录。[records.py](../apps/api/services/tenders/records.py) 负责通用记录、审批流转和结果登记。两个入口不互相导入。新代码按下表选择依赖，已有调用仍能通过 `task_bridge` 访问原有函数。

| 需要处理的问题 | 直接使用的模块 | 注意事项 |
|---|---|---|
| 判断状态、来源和操作人 | [record_policy.py](../apps/api/services/tenders/record_policy.py) | 不读数据库和文件。旧草稿未锁定，但新版任务只允许新建或覆盖编制中记录 |
| 查询记录、等待行锁 | [record_access.py](../apps/api/services/tenders/record_access.py) | 登记前用 `find_record`，允许查不到。审批、章节标记和历史预览用 `get_record_row`，新版记录再次加锁读取并刷新缓存。查询不代替权限检查，也不提交事务 |
| 确认、驳回、检查证据 | [task_version.py](../apps/api/services/bidgen/task_version.py) | `validate_for_approval` 先校验确认和文件，再检查证据。提交时核验关键项，终审、标记已提交或已中标时核验全部。驳回只撤销确认时间 |
| 复制和核对交付文件 | [task_snapshot.py](../apps/api/services/bidgen/task_snapshot.py) | 普通和融合任务共用清单校验、文件摘要、原文保存和清理逻辑 |

工作台和融合路由通过 `records.prepare_and_generate` 调用生成流程。版本确认响应复用 `records.record_to_dict`，保持记录详情和审批列表的字段含义一致。

| 排查场景 | 判断依据 | 实际处理 |
| --- | --- | --- |
| 普通任务登记 | 生成目录中的 `business` 和 `technical` | 商务卷为主文件，技术卷单独登记。表单取本次分标、分包和企业资料。缺卷时在复制前阻断 |
| 融合任务登记 | 本次确认的表单和暂存目录中的 `full` | 直接沿用已确认的主体、分包和截止时间。有独立技术卷时一并登记。内部预览不经过正式登记 |
| 重复打开 | 记录归属、工作流状态、生成时间和内容摘要 | 编制中且版本相同、清单与文件齐全时复用。普通任务丢失副本时可用生成目录补登记，补登记后需重新确认。审批中或已定稿的记录保持冻结 |
| 写入或提交失败 | `register_result` 中的 `ExitStack` 和数据库事务 | 文件创建后立即记录清理动作。失败时回滚数据库，只清理本次新建的文件。原文变化时另存，旧版质检依据和报告保留 |
| 提交成功 | `TenderRecord.brief_json.bidgen.snapshot` 指向新清单 | 解除新文件的回滚动作，清除旧质检报告，再按旧清单回收副本。清单无法核对时保留文件并记日志。文件被占用时继续清理其他文件 |
| 确认或提交审批 | 清单中的任务 ID、版本、交付项和文件 SHA-256 | 先检查清单是否为空、缺项、重复引用同一文件或版本失效，再逐项校验实际内容。审批还需通过原有的证据等级检查 |

核对路径时，从记录中的 `snapshot` 找到 `tenders/*.bidgen.json`，按 `files[].name` 与 `stored` 对应到实际副本。原文位于 `tender-invitations/<invitationId>.txt`。进程被强制终止时，内存中的清理动作可能没有执行，排查遗留文件时应先核对数据库引用。

相关回归包括[普通任务与审批](../tests/bidgen/test_bidgen_task_bridge.py)、[融合任务](../tests/bidgen/test_bidgen_fusion.py)和[失败恢复](../tests/bidgen/test_bidgen_task_recovery.py)。

### 压缩包和电缆

[压缩包路由](../apps/api/routers/tender_package.py) 使用 [PackageStore](../apps/api/services/tender_package/web.py) 维护向导状态和修订号。[电缆结构化路由](../apps/api/routers/cablepkg.py) 提供试导入与应用入口。需求取值与证据门槛看 [derive](../apps/api/services/cablepkg/derive.py) 和 [gate](../apps/api/services/cablepkg/gate.py)。通用 Word 生成还会调用电缆模块中已有的表单清理、资料复用和图像检查工具。

这些模块没有全部使用同一套任务模型。扩展嵌套包时，先确认原路径、父包、分包、资料范围和交付清单如何传递，不应假定所有入口已实现统一的 PackageTree 或 DeliveryManifest。保护范围与适配器白名单见 [AGENTS.md](../AGENTS.md)。

## 从邀请书到表单

通用接口和工作台共用 [parse_invitation](../apps/api/services/tenders/extract.py)。排查时先定位原件、合并正文和表单字段，避免把模型候选项当成已匹配的公司资料。

| 排查问题 | 先看哪里 | 核对依据 |
| --- | --- | --- |
| 哪份上传失败了 | `_validate_uploads` → `_read_invitation` → `_save_invitation` | 1–5 份 Word，旧版 DOC 先转 DOCX。PDF、转换失败、单份正文少于 20 个字符都会阻断。多份共享 OCR 页数预算 |
| 原文是否完整 | [save_sources](../apps/api/services/tenders/invitation_attachment.py) | 各份正文按上传顺序以两个换行连接。首份文件决定 `invitationId`，在 `tender-invitations/` 核对同名 TXT 和 `.sources.json` 的原名、路径及邀请函标记 |
| 模型超时或字段被覆盖 | `_extract_fields` → [分块抽取](../apps/api/services/tenders/extract_chunks_optimized.py) → `_prepare_brief` → `_apply_local_rules` | 超时会保留已保存的原文并返回错误。分标和分包字段按各自键合并，已有有效招标编号优先。投标人、法人等空缺只从同一公司的资料补充 |
| 报价来源不对 | `_prepare_quotes` → `_apply_quotes` → [报价表](../apps/api/services/tenders/quote.py) | 文件和记录互斥。多份报价按表头合并，失败项单独提示。记录按当前用户加载。没有可用来源时清除旧清单和对应自动总价 |
| 大纲和预览不一致 | [邀请书格式](../apps/api/services/tenders/invitation_format.py) 和 `_supplement_format` | 原生大纲先查主文件，授权要求取自合并全文。缺少格式章时才查知识库建议。截取预览稿可使用另一份含格式章的附件，仍归属主文件 ID |
| 必交资料或缺件提示不对 | [邀请书资料匹配](../apps/api/services/tenders/invitation_materials.py) | `bind_candidates` 先结合条款与大纲绑定资料。补全章节和复核原文后，再计算必交项、选用项与缺件。新增占位项的文件数为零 |
| 分册选择被改动 | `_finish_brief` → `_parse_result` | 分册建议与用户锁定的生成卷别分别处理。返回前核对 `brief` 和顶层资料键一致 |

优先运行[入口回归](../tests/tenders/parsing/test_invitation_pipeline.py)、[多文件与 OCR](../tests/tenders/parsing/test_tender_multi_upload.py)和[项目字段与旧版 Word 转换](../tests/tenders/parsing/test_tender_project_extraction.py)。入口回归使用临时目录、真实 DOCX 和 XLSX 样本，模型和数据库由测试替身提供。

## 附件匹配与资料读取

排查缺件时，先查资料是否被选中、是否找到可用文件、文件内容是否与要求冲突。最后再查 Word 中的放置位置。

| 排查顺序 | 负责模块 | 判断依据 |
| --- | --- | --- |
| 1. 邀请书要求 | [match](../apps/api/services/tenders/match.py)、[material_identity](../apps/api/services/tenders/material_identity.py) | 资料类别、名称和来源共同决定匹配。未识别的资料沿用原有编号算法。同属信用资料的两个查询网站仍需分开 |
| 2. 合并本标资料 | [material_slots](../apps/api/services/tenders/material_slots.py)、[material_catalog](../apps/api/services/tenders/material_catalog.py) | 保留上传和隐藏状态，按别名合并需求编号。先看显式指定的章节，再找专章标题，最后检查正文 |
| 3. 找到原件 | [library_kb.resolve_attachments](../apps/api/services/tenders/library_kb.py)、[slot_files](../apps/api/services/tenders/slot_files.py) | 企业资料库已绑定时禁用公共目录回退。旧版上传由生成流程传入同一目录的读取函数。项目图纸按邀请书编号隔离 |
| 4. 核对正文 | [material_content](../apps/api/services/tenders/material_content.py) | PDF 标题优先。类别或来源明确冲突时返回拒用原因，空白扫描件和读取失败分别保留诊断状态。缓存以路径、修改时间与文件大小区分版本 |

主体校验通过 [word_structure](../apps/api/services/tenders/word_structure.py) 处理跨格式的文字片段。历史摘要从 [tech_text](../apps/api/services/tenders/tech_text.py) 判断技术方案是否已有内容，摘要只保留写作状态。现有调用方仍可通过 `placeholders.collect_slots`、`match.material_content_check` 和 `categories.tech_plan_text` 调用原入口。

## 从表单到组卷输入

通用生成和工作台从 [records.prepare_and_generate](../apps/api/services/tenders/records.py) 读起。这里会更新传入的 `BidBrief`，返回文件信息和附件匹配报告。记录保存与审批由外层处理。演示和已确认的融合批次按上面的入口说明分流。

| 想改的行为 | 代码位置 | 需要保持的约束 |
|---|---|---|
| 表单与报价校验 | `_prepare_brief`、`_apply_confirmed_quote` | 先核对报价来源和业绩主体，再按邀请书补齐要求。确认表要匹配用户、确认状态和邀请书，金额按十进制核对 |
| Word 原件绑定 | `_word_library_inputs` → [word_candidates 和 word_binding_outline](../apps/api/services/tenders/generation_materials.py) | 只传入公司与内容校验通过的原件。重试时保留旧绑定，资料变更需复核 |
| 扫描件与资料来源 | [prepare_materials](../apps/api/services/tenders/generation_materials.py) → `GenerationMaterials` | 先按公司筛选，再合并本次授权资料，按业绩和人员过滤，最后应用工作台附件。缺项检查保留原始附件，渲染、匹配计数和过期检查使用排除 Word 后的附件 |
| 按卷起草 | [GenerationPlan 和 prepare_drafts](../apps/api/services/tenders/generation_drafts.py) | 商务内容需要评分和承诺，技术内容优先使用技术包。合卷与双卷都准备两类内容。工作台保留已保存的技术章节。临时参考资料只加入起草副本 |
| 返回结果 | `_generation_warnings`、`match_attachments`、`_generated_volume_status` | 单卷重生成可以沿用另一卷的就绪状态，双卷重生成只看本次产物。Word 缺项提示按实际复制或填充结果核销 |

**分卷起草的判断顺序**由 `GenerationPlan` 统一控制。单独生成商务卷时，即使原大纲包含空白技术章节，也不会起草技术包或补写技术正文。只有本次包含技术卷且允许重写章节时，才先尝试技术包。技术包没有产出时，再检查自动起草开关和原大纲中尚未完成的技术章节。用户选择的临时参考资料只加入起草副本。

评分先读格式章，未找到评分项时才用有效的邀请书编号查找 Word 原件。并行时评分与技术包使用独立会话和表单副本。普通评分异常可以降级，技术补写会保留此前的告警。技术包异常或任务取消会阻止后续承诺生成和文档写入。

优先运行[生成准备回归](../tests/tenders/generation/test_record_preparation.py)和[附件组卷回归](../tests/tenders/materials/test_tender_material_slots.py)。前者隔离模型和存储，后者会把测试扫描件写进真实 DOCX 并检查位置。

## 单卷生成如何阅读

先看 [generate.py 的 generate_bid](../apps/api/services/tenders/generate.py)，再跳到 [volume_document.py](../apps/api/services/tenders/volume_document.py) 的对应方法。入口会更新传入的 `BidBrief`，调用方不能把它当成只读快照。

| 阶段 | 关键约束 | 改动后优先验证 |
|---|---|---|
| 生成前 | 更新投标日期，准备资料需求，判定原版格式并校验草稿主体。只有核验通过的商务卷可单独复制资质 PDF | 公司不匹配、缺件、技术卷和综合卷 |
| assemble | 默认使用 [assemble_bid_docx](../apps/api/services/tenders/assemble.py)，需求驱动模式改用 [build_bid_docx](../apps/api/services/tenders/document.py)。记录标题来源，按入口和分支决定排版时机 | 两个组卷入口、原版标题样式 |
| fill_word_materials | 修正保证金与授权字段，按卷选择 Word 绑定，清理时仍需完整绑定清单 | 覆盖同标题资料、空绑定、跨卷绑定 |
| fill_forms_and_invitation | 填表和邀请书写入器直接保存文件。重读最新版本后，按回执清理占位，跳过目录区域 | 原表不丢失、无关缺件保留、附件顺序 |
| recover_toc | 先尝试重建。失败时保留提示。原版目录修正孤立书签后仍须通过强校验，校验异常继续向上传递 | 目录缺项、错误书签、目录不可重建 |
| finalize_layout | 普通临时目录用本地排版。路径等于仓库下 storage/tenders 时进行 Word 分页，再次审计。两次提示去重，结果取最后一次 | 改 storage_root 后的行为、页码、主体校验、审计结果 |
| 质量与交付 | 按实际文档检查图片与评分，技术卷优先采用已有评分诊断。独立 QA 文件保存失败会记日志。最后组装返回字段 | 技术卷用 techDocxFile，商务及综合卷用 docxFile。空值语义保持兼容 |

双卷在 `generate_pair` 中并行执行，退出线程池后按商务、技术的固定顺序处理结果。卷别各自拥有文件路径，但 `model_copy` 是浅拷贝，嵌套对象与资料输入仍可能共享。新增并发写入前要验证对象归属。合并只覆盖既定字段，例如图片质量和资料覆盖按卷合并，不能假定所有返回字段都自动合并。

[编排回归](../tests/tenders/generation/test_generation_pipeline.py) 使用真实 DOCX 文件及隔离的资料和 Office 依赖。它不能替代在真实 Word 中检查最终分页。

## Word 组卷如何阅读

[assemble_bid_docx](../apps/api/services/tenders/assemble.py) 负责大纲入口和需求识别。[build_bid_docx](../apps/api/services/tenders/document.py) 兼容原版格式、需求清单和固定模板入口。两个入口都可以调用 `render_volume` 处理单卷，渲染器和收尾逻辑不能反向调用入口。排查时先确认调用入口和 `layoutMode`、`requirementsDriven`、`volume`、`technicalPackage`。

| 入口 | 判断与处理 | 关键约束 |
|---|---|---|
| 需求清单 | `_try_requirement_assembly` 在表单副本上识别要求，命中后交给 `build_bid_docx`，后者以 `requirements` 模式直接调用 `render_volume` | 外层只同步资料结果。没有对应正文时保留“本卷待核对事项”，避免循环回退 |
| Word 格式章 | `_try_original_format` 先填原件副本，再补入适用的技术正文和商务响应 | 上传过邀请书却找不到格式章时返回 422。保留原件标题样式 |
| 大纲新建 | `_assemble_outline` 根据卷别选取章节，`_OutlineWriter` 写封面、目录、正文、附件和页码 | 显式空附件字典表示已过滤。只有未传附件映射时才能采用本地附件 |
| 固定模板 | `_build_fixed_template` 填写第五章模板。普通非原版、非需求卷大纲为空时也可直接回退到这里 | 不重新分流。模板文件缺失时保留错误 |

**排版时机。** 大纲入口直达 `render_volume` 时传递 `defer_layout`。旧版 `build_bid_docx` 只有固定模板分支允许延后排版，其原版与需求分支立即排版。合并调用路径时要保留这个差异，否则技术卷和综合卷的样式、正文 XML 或提示可能变化。

### 第八阶段 E 的职责划分

| 修改意图 | 从哪里读起 |
|---|---|
| 选择章节、安排写入顺序 | [assembly_plan.py](../apps/api/services/tenders/assembly_plan.py) 制定计划，[outline_writer.py](../apps/api/services/tenders/outline_writer.py) 为每卷保存写入状态，[assembly_finish.py](../apps/api/services/tenders/assembly_finish.py) 依次处理落盘结果 |
| 填充原件、复制表单、写普通正文 | [original_content.py](../apps/api/services/tenders/original_content.py) 定位原有章节，[copied_forms.py](../apps/api/services/tenders/copied_forms.py) 保留复制函件结构，[body_render.py](../apps/api/services/tenders/body_render.py) 处理段落和正文表格 |
| 调整目录和标题 | [chapter_render.py](../apps/api/services/tenders/chapter_render.py) 写入封面、标题和目录，[word_bookmarks.py](../apps/api/services/tenders/word_bookmarks.py) 操作书签与页码缓存，[directory_guard.py](../apps/api/services/tenders/directory_guard.py) 识别目录保护区域 |
| 处理空栏、签字和表格 | [form_blanks.py](../apps/api/services/tenders/form_blanks.py) 定位跨文本片段的空栏并保护日期来源，[word_fields.py](../apps/api/services/tenders/word_fields.py) 处理字段和样式，[word_sections.py](../apps/api/services/tenders/word_sections.py) 写报价、偏离、业绩和图纸 |
| 统一交付版式 | [word_cleanup.py](../apps/api/services/tenders/word_cleanup.py) 处理正文、表格和落款。真实 Word 分页由 [finalize_word_layout](../apps/api/services/tenders/assemble.py) 执行 |

新增调用优先从实现模块导入。两个旧入口保留已有调用方使用的名称，避免为了复用一个书签、日期或正文函数而重新加载整个组卷流程。

**目录与正文。** [assembly_plan.py](../apps/api/services/tenders/assembly_plan.py) 的 `select_outline` 决定大纲，`subset_outline` 处理裁卷层级，`iter_chapters` 决定每一节使用模块、草稿、原文、扫描件还是待填写表格。正文可以跳过重复报价，`Chapter.index` 仍保留它在大纲中的位置。改章节规则时优先测试写入动作和位置，再看实际 DOCX 中的书签、页码引用和图片。

**写入与收尾。** 资料附件先尝试放在所属章节，剩余资料交给 `place_unmatched_slots`。大纲写完后进行一次资料校验。原版格式章和新建文档都进入 [finish_assembly](../apps/api/services/tenders/assembly_finish.py)，按技术包、资料、商务响应、目录、暗标脱敏和标题处理的顺序读取最新文件。技术卷最终脱敏需要原始身份信息，正文必须使用已筛选的表单。延后排版只跳过本阶段的正文排版。

[组卷回归](../tests/tenders/generation/test_assembly_pipeline.py) 覆盖分支决策和真实 DOCX 读写。复制函件里的保证金空栏由 [fill_copy_blanks](../apps/api/services/tenders/outline.py) 填写，金额为零、未提供金额、同页其他费用需要分别验证。

### 第八阶段 F 的原版格式识别与附件放置

排查附件落错位置时，先看原件能否定位到正确的章节，再看该资料归属哪个章节，最后检查成品里的书签和图片。三个问题分别对应下面的代码。

| 排查顺序 | 文件和职责 |
|---|---|
| 1. 原件路径 | [format_source.py](../apps/api/services/tenders/format_source.py) 定位格式章缓存，核对来源标记，必要时从 Word 原件重新截取。截取会更新缓存。原件保持只读。 |
| 2. 可用正文 | [format_index.py](../apps/api/services/tenders/format_index.py) 识别封面、格式章、目录缓存和正文标题。[section_index.py](../apps/api/services/tenders/section_index.py) 依据编号与样式划分资料章节，识别句群、表格和可复用空白。 |
| 3. 原表字段 | [form_values.py](../apps/api/services/tenders/form_values.py) 根据主体和标签选取已有值。原表字段和证据附件分别处理。 |
| 4. 资料归属 | [material_ownership.py](../apps/api/services/tenders/material_ownership.py) 合并别名、筛选来源与人员、识别原表要求，再确定章节及插入边界。缓存记录章节、同名章节序号和来源文字，不能跨次复用旧的 XML 节点。 |
| 5. 物理写入 | [material_placement.py](../apps/api/services/tenders/material_placement.py) 清理失效标记，按原文位置倒序处理，重新定位失效锚点，调用入口传入的写入器。写入失败时尝试文字占位并记录原因。 |
| 6. 落位核对 | `section_index.material_output_coverage` 对照实际结果书签统计缺失、重复和错章。检查交付件时还要确认图片和资料来源，已有空框不代表真实扫描件齐全。 |

`section_materials.append_section_materials`、`placeholders.place_unmatched_slots` 和 `scan_placement.place_library_scans` 共享同一条附件放置流程。显式传入空的 `media` 映射表示筛选后没有资料，只有 `None` 才允许按槽位读取本地文件。目录与说明区禁止插入附件。找不到指定章节时，受保护目录场景保留提示，其他场景沿用原有兜底规则。

本阶段现有调用方的调整如下，文件均位于 `apps/api/services/tenders/`。

| 文件 | 调整原因 |
|---|---|
| `pdf_format.py`、`native_format.py`、`assembly_finish.py` | 把格式章取件方式传给目录恢复流程，保留原件路径覆盖和旧调用入口。 |
| `word_structure.py`、`outline.py`、`classifier.py` | 共用 Word 段落构造、目录标题匹配及物理覆盖统计，避免从高层生成模块导入。 |
| `section_materials.py`、`placeholders.py`、`scan_placement.py` | 共用归属计划、锚点恢复和块写入器，保留章节编号读取与写入失败处理。 |
| `material_intents.py`、`material_store.py`、`requirement_bid.py` | 资料需求、存储与需求卷判断直接读取格式索引。 |
| `bid_archive.py`、`business_render.py`、`full_bid_sections.py`、`original_content.py`、`technical_toc.py` | 归档、内容补写与目录处理直接调用共用的标题和目录识别规则。 |

[依赖与落位测试](../tests/tenders/materials/test_format_placement_boundaries.py) 覆盖间接反向依赖、跨卷筛选、重复落位、空框升级、原表和图片来源。[原目录测试](../tests/tenders/toc/test_tender_source_toc_sizes.py) 在独立的原件读取层注入样例路径，保留原有断言。

### 第八阶段 G 的原版格式分流与大纲解析

排查“选错模板”时，先确认上传时识别出的格式章，再看生成前如何处理客户端保存的旧状态。排查“章节错位”时，先检查恢复后的大纲、层级和卷别，再查目录与正文的写入结果。

| 处理环节 | 文件和职责 |
|---|---|
| 上传与预览 | [invitation_format.py](../apps/api/services/tenders/invitation_format.py) 从主文档抽取标题，授权判断使用合并全文。[invitation_attachment.py](../apps/api/services/tenders/invitation_attachment.py) 可从附件选取预览来源。两者直接使用格式索引或截取服务。`extract.py` 从 `tech_text.py` 读取旧版技术字段。 |
| 原件与全文 | [format_source.py](../apps/api/services/tenders/format_source.py) 提供未裁剪的邀请书全文和格式章路径。[format_index.py](../apps/api/services/tenders/format_index.py) 识别格式章，核对封面和目录骨架。目录可以包在 Word 内容控件中，正文里的制表符不能证明目录存在。 |
| 大纲解析 | [outline.py](../apps/api/services/tenders/outline.py) 优先读取格式章目录，缺少目录时再推断正文标题。两条路径共用去重和正文挂接，保留字母小节的原文。只有从正文推断时才根据表单内容修正报价来源。 |
| 卷别判断 | [volume_rules.py](../apps/api/services/tenders/volume_rules.py) 处理章节类型、标题和资料键的优先级。`classifier.py` 和大纲直接使用规则。`categories.py` 保留旧入口和草稿检查。 |
| 原版优先 | [native_outline.py](../apps/api/services/tenders/native_outline.py) 的 `prefer_native_format` 优先使用原件正文格式章，缺失时再看已存章节。命中后关闭需求模式。仅在大纲为空或含旧需求分组时重建顺序，按标题复用人工编辑，再补必要章节，最后从 Word 样式恢复层级。 |
| 需求分流 | [requirement_bid.py](../apps/api/services/tenders/requirement_bid.py) 先尝试原版。未命中时，显式需求模式直接合成。自动进入需求模式须同时具备邀请书标识、实质要求和不完整的格式。其余情况沿用原先选择。 |
| 需求大纲 | [requirement_outline.py](../apps/api/services/tenders/requirement_outline.py) 依次合并基础章节、具名表单、附加证明和分类要求。只对分组内的条目做编号清理，保留“第一部分”等完整组名和具名表单的原题。裁卷时只输出有可见子项的分组。 |
| 生成与写入 | `generate.py`、`document.py`、`pdf_format.py` 直接调用原版判断。`native_format.py` 保留兼容入口和 Word 写入逻辑。原版分支和需求分支均不回调正文生成器。 |

[分流边界测试](../tests/tenders/parsing/test_outline_boundaries.py) 检查直接和间接导入、旧需求分组恢复、手工编辑、段落级别覆盖、组名、具名声明来源与裁卷。比对实际成品时，需要分别核对目录行、正文标题和书签。包内 XML 对比不能替代 Word 实际分页检查。

### 第八阶段 H 的正文渲染与技术章节

普通正文和技术卷都可能出现 Markdown 表格。两条路径共用解析和写入，只有技术章节根据招标工期决定进度表能否保留。排查时先确定输入的表格类型，再查所选章节、插入位置和最终目录。

| 排查对象 | 文件与职责 |
|---|---|
| 普通正文和表格 | [body_render.py](../apps/api/services/tenders/body_render.py) 保留普通管道表和表单的识别规则。[body_tables.py](../apps/api/services/tenders/body_tables.py) 根据第二行分隔符识别 Markdown 表格，在锚点所在节计算列宽，返回新表格节点，供后续段落继续插入。 |
| 技术卷入口 | [technical_render.py](../apps/api/services/tenders/technical_render.py) 只消费已准备好的技术包。评分章按正文标题插入导语和小节。原版要点按原有标题和书签定位，保留表头与已填单元格，按需加入计划图。找不到指定位置仍报错。 |
| 标题和原件 | [technical_headings.py](../apps/api/services/tenders/technical_headings.py) 管理标题样式、自动编号和最后的段落对齐。`technical_package.py` 和渲染入口共用 `format_rules.py` 的标题匹配规则，直接从 `format_source.py` 读取格式章。 |
| 工期与进度表 | [technical_schedule.py](../apps/api/services/tenders/technical_schedule.py) 把结构化计划分配到匹配的评分项，在该位置替换旧计划表。没有结构化计划时，优先使用工期内的正文表，最后才从原文提取阶段、动作和核验依据。缺项时保留提示。 |
| 导语与交付清理 | [technical_intro.py](../apps/api/services/tenders/technical_intro.py) 提供导语和投标有效期规则。`word_cleanup.py` 直接使用相同模板和技术段落样式规则。 |
| 匿名处理 | [technical_anonymity.py](../apps/api/services/tenders/technical_anonymity.py) 提供文字匿名处理和未引用图片清理，技术正文、目录和 `pdf_format.py` 的交付清理共用。 |
| 评分项重复度 | [scoring_quality.py](../apps/api/services/tenders/scoring_quality.py) 为每个评分项建立一次字符二元组集合。`generate.py` 和技术卷渲染直接使用它，`scoring_points.py` 保留原接口。评分章统计实际写入的段落，原版要点统计技术包中的正文。 |
| 目录 | [toc_projection.py](../apps/api/services/tenders/toc_projection.py) 按正文顺序同步目录、书签及缺项检查。`technical_toc.py` 保留原入口，负责串联正文清理、目录同步、页码回填和排版。单独同步目录不会触发整份交付清理。 |

[技术正文边界测试](../tests/tenders/generation/test_technical_render_boundaries.py) 检查间接导入、分节列宽、计划表来源、工期边界、暗标信息、图片引用和评分重复度。比较成品时同时核对正文、表格、书签、图片和生成提示。临时插入的 XML 节点只能在所属文档内复用。

### 第八阶段 I 的评分依据与技术方案起草

先核对原表分值和出处，再看资料是否属于当前项目，最后检查章节正文和偏离表。评分正文和技术方案各自调用共享规则，两条路径之间不再互相导入。

| 排查对象 | 文件与职责 |
|---|---|
| 评分条款和引用 | [scoring_basis.py](../apps/api/services/tenders/scoring_basis.py) 读取评分表，保留条款号、分值范围和 Word 块位置。抽取分值与原表冲突时保留原表并记录差异。项目条款可引用前附表和原文，人员等主体信息只查已匹配的上传资料和资料库。 |
| 资料上传和检索 | [technical_upload.py](../apps/api/services/tenders/technical_upload.py) 保存上传原件、文件名、页码或块号。[technical_sources.py](../apps/api/services/tenders/technical_sources.py) 兼容旧文本，先核对项目归属，再建索引。多章按标题和对应要求检索。仅有一个“技术方案”总章且没有绑定要求时，标题未命中才按项目名补查已匹配资料。 |
| 评分自查与偏离表 | [technical_scoring.py](../apps/api/services/tenders/technical_scoring.py) 供整卷起草、单章补写和缺项检查共用。评分权重为零也算评分项。评分响应移入自查表，检查目标章节是否为空。普通技术要求有明确响应时保留，已有人工行优先。 |
| 历史与知识库 | [knowledge_recall.py](../apps/api/services/tenders/knowledge_recall.py) 负责筛选知识库结果，整卷起草只提取写作结构。[history_text.py](../apps/api/services/tenders/history_text.py) 清理历史章节片段，技术起草无需加载归档任务。[tech_text.py](../apps/api/services/tenders/tech_text.py) 统一章节类型和缺项文案。 |
| 生成入口 | [scoring_points.py](../apps/api/services/tenders/scoring_points.py) 组织评分正文与引用。[gen_tech_plan.py](../apps/api/services/tenders/gen_tech_plan.py) 按既有可编辑章节起草，保留上传路由入口。[tech_draft.py](../apps/api/services/tenders/tech_draft.py) 处理交互式补写。[technical_package.py](../apps/api/services/tenders/technical_package.py) 直接读取评分依据、资料和写作参考。 |

[评分与起草边界测试](../tests/tenders/technical/test_scoring_boundaries.py) 使用手写评分表、项目资料和人工偏离行，验证原表优先、引用顺序、分值为零、缺项提醒、资料隔离和历史片段清理。静态检查包含函数内的间接导入。

### 第八阶段 J 的商务响应与原版组卷

[组卷计划](../apps/api/services/tenders/assembly_plan.py)和[原版填充](../apps/api/services/tenders/original_content.py)直接用 `business_draft_policy.chapter_role` 识别商务优惠、承诺和偏离表。偏离表按表格处理，人工承诺沿用原文。组卷时无需加载商务起草入口。

大纲组卷从 `tech_text.chapter_draft_text` 读取已有正文和技术方案说明，完整标目录从 `volume_rules.is_volume_label` 判断卷标。`categories` 保留两个旧入口。[组卷边界测试](../tests/tenders/generation/test_business_assembly_boundaries.py)覆盖章节回填、卷标、商务角色和间接导入。

### 第八阶段 K 的历史归档与预览

[原件读取](../apps/api/services/tenders/history_source.py)统一选择上传原件或分卷文件，按 Word 正文块范围定位章节。目录保留完整标题和起始块号，反馈按卷别和标题前 40 字关联。预览通过权限检查后，按卷别和块号切片。

[归档准备](../apps/api/services/tenders/history_chapters.py)从大纲和 Word 提取正文，过滤封面、报价等章节并脱敏。脱敏后不足 40 个非空白字符的正文仍可在原文中预览，但不会入库。归档任务单向调用标记绑定，目录与预览均可独立读取原件。[历史章节边界测试](../tests/tenders/workflow/test_history_boundaries.py)覆盖旧版标题层级、跨卷同名章节、原件路径、脱敏长度和越权访问。

### 第八阶段 L 的生成与交付质检

生成器通过 [qa.py](../apps/api/services/tenders/qa.py) 读写分卷评分诊断。质检检查生成稿时，从 [assets.py](../apps/api/services/tenders/assets.py) 解析交付文件，只在标书输出目录内查找。文件名不合法返回 400，合法但文件不存在返回 404。用户上传的复核稿单独读取，路径不存在返回 422。下载调用方仍可使用 `generate.resolve_output_file`。

质检与[人工复核](../apps/api/services/tenders/qa_review.py)共用 [qa_text.py](../apps/api/services/tenders/qa_text.py) 的文本归一化规则，保留 `qa.compact_text` 入口。重检时只有类别与归一化后的要求都匹配，才继承人工复核结果。[交付边界测试](../tests/tenders/generation/test_delivery_boundaries.py)同时检查通用标书服务是否重新出现静态循环依赖。

## 哪些地方最难维护

以下是重构前的静态快照。按 AST 扫描 apps/api、packages、workers，排除 tests、test_*.py、conftest.py 和 versions 目录。统计含注释和空行，函数包含异步及嵌套定义，行数只用于定位阅读成本。

- 共 378 个 Python 文件、115,535 行、4,504 个函数。90 个函数超过 100 行，20 个超过 200 行。通用标书占 53,628 行，包含其中 14 个超过 200 行的函数。
- [assemble_bid_docx](../apps/api/services/tenders/assemble.py) 713 行，[parse_invitation](../apps/api/services/tenders/extract.py) 507 行，[文档段落填充](../apps/api/services/tenders/document.py) 417 行，`_prepare_and_generate` 406 行。一次改动经常同时穿过数据补充、外部调用与文件写入，出错后难以判断哪一步已经落盘。
- [task_bridge](../apps/api/services/bidgen/task_bridge.py) 读通用标书记录状态，[records](../apps/api/services/tenders/records.py) 反向调用任务快照和证据检查。[知识库分类](../apps/api/services/knowledge/classify.py) 也使用标书主体规则。双向引用增加独立测试成本，局部导入只能推迟加载。
- [AI 路由](../apps/api/routers/ai.py) 中 `ai_chat` 372 行，其中嵌套的事件生成器 329 行。流式返回、召回、工具调用、异常与消息保存共享上下文，必须分别验证正常完成、客户端取消和工具失败。
- 本地加载 FastAPI 的 OpenAPI 得到 190 条路径。电缆路由文件还声明了 `score_router`，但应用只注册了 `cablepkg.router`，接口表未见 `/cablepkg/score-check`。是否应开放需要核对产品入口、权限和接口测试，本轮未改路由。

## 如何复查后端依赖

在仓库根目录使用项目虚拟环境运行以下命令。

```powershell
python scripts/maintenance/backend_dependencies.py
python -m pytest tests/tenders/workflow/test_record_boundaries.py tests/core/test_permissions.py tests/core/test_document_rules.py -q
python -m pytest tests/tenders/materials/test_material_boundaries.py tests/tenders/materials/test_tender_material_slots.py -q
python -m pytest tests/tenders/materials/test_format_placement_boundaries.py tests/tenders/materials/test_tender_material_anchor_recovery.py tests/tenders/materials/test_tender_material_layout.py -q
python -m pytest tests/tenders/workflow/test_history_boundaries.py tests/tenders/workflow/test_history_chapter_preview.py tests/tenders/workflow/test_tender_archive_feedback.py -q
python -m pytest tests/tenders/generation/test_business_assembly_boundaries.py -q
python -m pytest tests/tenders/technical/test_scoring_boundaries.py tests/tenders/technical/test_scoring_source.py tests/tenders/technical/test_tender_tech_complete.py -q
python -m pytest tests/tenders/generation/test_technical_render_boundaries.py tests/tenders/toc/test_technical_toc.py tests/tenders/generation/test_tender_title_cleanup.py -q
python -m pytest tests/tenders/parsing/test_outline_boundaries.py tests/tenders/parsing/test_invitation_pipeline.py tests/tenders/parsing/test_tender_requirements.py -q
python -m pytest tests/tenders/generation/test_render_boundaries.py tests/tenders/generation/test_assembly_pipeline.py tests/tenders/generation/test_generation_pipeline.py tests/tenders/forms/test_tender_blank_spans.py -q
```

[静态扫描](../scripts/maintenance/backend_dependencies.py) 覆盖 `apps/api`、`packages` 和 `workers`，不启动应用。它把能沿导入路径互相到达的模块归为一组。函数内导入、相对导入和类型检查分支都参与统计，动态加载不在范围内。静态循环需要结合调用时机判断，单凭统计无法断定应用启动会失败。

2026-12-15 的扫描中，最大的循环依赖组在拆分投标记录与任务登记后从 79 个模块缩小到 60 个，拆分菜单规则和资源授权后缩小到 57 个。[记录边界测试](../tests/tenders/workflow/test_record_boundaries.py) 检查登记与审批入口是否重新进入循环。[权限边界测试](../tests/core/test_permissions.py) 检查服务层对 HTTP 入口的反向导入，以及公共权限模块是否重新进入循环。测试不依赖全库模块总数。

抽出共享文档规则后，最大循环组缩小到 43 个模块，全部在通用标书服务内部。[文档规则测试](../tests/core/test_document_rules.py) 检查共享模块是否反向引用业务代码、知识库是否导入报价或标书、报价是否导入标书，并检查三个业务包之间的间接循环。

拆分标书附件匹配、企业资料读取和历史摘要后，最大循环组从 43 个模块缩小到 35 个。[资料边界测试](../tests/tenders/materials/test_material_boundaries.py) 检查这些读取入口能否通过直接或间接导入返回组卷流程，同时覆盖资料来源、企业范围、旧版上传、章节优先级和历史摘要。

组卷与内容填充拆分后，最大循环组从 35 个模块缩小到 33 个。`assemble` 和 `document` 均已退出循环。[渲染边界测试](../tests/tenders/generation/test_render_boundaries.py) 约束入口、计划、写入与公共 Word 操作的依赖方向，并检查目录域、表格前书签、页码、日期和分支排版时机。测试不把全库循环组的大小作为通过条件。

原件识别和资料放置拆分后，最大循环组从 33 个模块缩小到 28 个。`section_materials`、`placeholders` 和 `scan_placement` 已退出循环。`native_format` 不再直接导入 `pdf_format`，两个模块仍经其它业务模块间接相连。

分开原版分流与大纲解析后，最大循环组从 28 个模块缩小到 22 个。`outline`、`classifier`、`requirement_bid`、`invitation_format`、`invitation_attachment` 已退出循环。该阶段结束时仍有 `native_format` → `body_render` → `technical_render` → `pdf_format` → `native_format` 的间接依赖。

拆分正文表格、技术章节和目录同步后，最大循环组从 22 个模块缩小到 18 个。`body_render`、`technical_render`、`technical_toc` 和 `word_cleanup` 已退出循环。通用表格不依赖技术卷，技术卷写入也不再直接或间接调用原版组卷、技术包起草和评分项生成。

拆分评分依据和技术方案起草后，最大循环组从 18 个模块缩小到 8 个。`scoring_points`、`gen_tech_plan`、`tech_draft`、`technical_package`、`extract`、`invitation_materials`、`material_intents` 退出循环。历史归档的 3 个模块从原大组中独立出来，因此全后端循环组数从 10 变为 11，涉及模块从 41 个降至 34 个。静态扫描未发现公共包反向导入 API 或服务层反向导入 HTTP 入口。

商务响应与原版组卷的 8 个模块退出循环。全后端静态循环依赖从 11 组 34 个模块降至 10 组 26 个模块。

历史归档、标记与预览退出循环后，全后端静态循环依赖从 10 组 26 个模块降至 9 组 23 个模块。

交付文件解析与质检文本规则拆出后，`generate`、`qa` 和 `qa_review` 退出循环。通用标书服务 `api.services.tenders` 的静态循环依赖已清零。全后端由 9 组 23 个模块降至 8 组 20 个模块。

## 后续改造顺序

每次只处理一处边界。先记录原有结果，再抽取可独立验证的步骤，保留调用方和失败语义。

其余 8 组涉及另一套标书解析服务、路由、压缩包、知识库、版式和数据库模型。涉及受保护文件的改动需要单独授权。

知识库后续若改动存储或队列，优先验证真实数据库多进程领取任务、长视频转写和向量库故障恢复。

更多测试命令见 [测试说明](../tests/README.md)。完整回归存在历史失败时，应逐项对比用例名称和失败原因，并单列新增失败。不要通过放宽断言、删除样本或批量跳过来获得通过结果。
