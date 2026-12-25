# 项目文档

[项目启动](../README.md) · [开发约定](../AGENTS.md) · [自动化测试](../tests/README.md) · [维护脚本](../scripts/README.md)

[后端阅读与改造指南](backend-architecture.md)　从 API 入口跟踪标书生成、知识库、对话和工作流，查看文件写入顺序及后续改造建议。

## 按问题找入口

| 想查什么 | 代码或说明 | 回归测试 |
|---|---|---|
| 邀请书如何拆分、提取和复用结果 | [解析入口](../apps/api/services/tenders/extract.py) · [分块与重试](../apps/api/services/tenders/extract_chunks_optimized.py) · [结构预解析](../apps/api/services/tenders/document_parser.py) | [抽取性能](../tests/tenders/parsing/test_tender_optimized_performance.py) |
| 特殊条款、签章与采购政策如何判定 | [条款分类](../apps/api/services/tenders/classifier.py) · [签章与政策](../apps/api/services/tenders/signature_check.py) | [特殊标记](../tests/tenders/parsing/test_tender_special_marks.py) |
| 目录层级、编号和原版格式如何处理 | [目录补全](../apps/api/services/tenders/native_format.py) · [编号规则](../apps/api/services/tenders/format_rules.py) · [子集目录](tender-subset-toc.md) | [目录测试](../tests/tenders/toc/) |
| 如何定位 Word 转换与格式章截取问题 | [旧版 Word 与项目事实](tender-doc-project-extraction.md) · [格式章截取](tender-format-slice.md) | [文档转换](../tests/documents/) · [表单格式](../tests/tenders/forms/) |
| 统一标书和压缩包如何验证 | [统一生成](../apps/api/services/bidgen/) · [共享工具](../apps/api/services/tender_shared/) | [统一生成测试](../tests/bidgen/) · [解包测试](../tests/tenders/parsing/test_package_unpack.py) |

其他资料包括[知识库视频契约](kb-video-contract.md)、[专项验证记录](verification/)和[功能计划](superpowers/plans/)。

## 标书专题与历史资料

以下保留原始文档。示例命令从仓库根目录执行。旧文档中的性能指标、行号和测试结果仅反映编写当时的情况。

- **抽取配置**　当前通用标书的 [extract.py](../apps/api/services/tenders/extract.py) 直接调用优化分块函数。未显式传入并发数时，该函数读取进程环境变量 `TENDER_EXTRACT_CONCURRENCY`，默认 6，范围 1–16。这条调用路径没有读取旧文档中的 `use_optimized_extraction` 开关。
- **旧测试名**　部分清单提到的 `test_json_repair.py`、`test_tracker_standalone.py` 和 `test_toc_numbering_fix.py` 不在当前测试树中。复跑请从上表或[测试说明](../tests/README.md)查找现有用例。
- **两个验收文件**　`ACCEPTANCE_CHECKLIST.md` 对应抽取优化，`ACCEPTANCE_TEST.md` 对应本地规则。二者都是人工验收文档。特殊标记说明中提及的 `IMPLEMENTATION_SUMMARY.md` 实际属于抽取优化。

| 主题 | 文档 | 内容 |
|---|---|---|
| 邀请书抽取 | [快速参考](tenders/extraction/QUICK_REFERENCE.md) | 分块大小、并发和重试的原始目标 |
| 邀请书抽取 | [抽取方案](tenders/extraction/EXTRACTION_OPTIMIZATION.md) | 分块、JSON 修复和回退设计 |
| 邀请书抽取 | [实施总结](tenders/extraction/IMPLEMENTATION_SUMMARY.md) | 抽取链路的改动与预期收益 |
| 邀请书抽取 | [验收清单](tenders/extraction/ACCEPTANCE_CHECKLIST.md) | 抽取功能的人工核对步骤 |
| 本地规则 | [规则速查](tenders/local-rules/LOCAL_RULES_QUICK_REF.md) | 定位模型返回后仍然耗时的步骤 |
| 本地规则 | [优化方案](tenders/local-rules/LOCAL_RULES_OPTIMIZATION.md) | 文档结构预解析、缓存与复用 |
| 本地规则 | [实施总结](tenders/local-rules/LOCAL_RULES_IMPLEMENTATION_SUMMARY.md) | 本地规则、性能记录和调用调整 |
| 本地规则 | [验收方案](tenders/local-rules/ACCEPTANCE_TEST.md) | 人工构造输入、对比结果和计时 |
| 排查与修复 | [排查清单](tenders/troubleshooting/TROUBLESHOOTING.md) | 识别异常时的日志和依赖检查 |
| 排查与修复 | [解析排错](tenders/troubleshooting/FIX_PARSE_ERRORS.md) | 数据库连接、解析异常与环境排查 |
| 排查与修复 | [识别故障复盘](tenders/troubleshooting/PARSE_ERROR_SOLUTION.md) | 具体故障的原因、处理与验证 |
| 排查与修复 | [变量名冲突](tenders/troubleshooting/FIX_VARIABLE_SHADOWING.md) | 原版格式组装时的命名冲突与修复 |
| 特殊标记 | [使用说明](tenders/special-marks/SPECIAL_MARKS_README.md) | 条款等级、签章、采购政策和暗标约束 |
| 特殊标记 | [实现记录](tenders/special-marks/SPECIAL_MARKS_IMPLEMENTATION.md) | 判定逻辑、涉及模块与当时的验证结果 |
| 目录排版 | [编号实现](tenders/toc/TOC_NUMBERING_IMPLEMENTATION.md) | 目录层级和序号生成 |
| 目录排版 | [编号总结](tenders/toc/TOC_NUMBERING_SUMMARY.md) | 目标样式、兼容性和验收示例 |
| 目录排版 | [缺项修复](tenders/toc/TOC_FIX_SUMMARY.md) | 目录缺失项归位与历史测试结果 |
| 历史计划 | [统一生成计划](tenders/history/UNIFIED_TENDER_GENERATION_PLAN.md) | 封面、目录、正文的顺序与去重设想 |
| 历史计划 | [阶段工作记录](tenders/history/TASK.md) | 2026 年 11 月的决策、样本、复跑记录与遗留问题 |

## 根目录文件用途

| 文件 | 用途与位置依据 |
|---|---|
| [README.md](../README.md)、[AGENTS.md](../AGENTS.md) | 项目入口和仓库开发约定。前者也用于 Poetry 项目元数据 |
| `.env`、[.env.example](../.env.example) | [后端设置](../packages/common/config.py)加载本地环境变量文件，示例文件供初始化和离线交付使用。本地文件不提交 |
| [pyproject.toml](../pyproject.toml)、[poetry.lock](../poetry.lock)、本机 `poetry.toml` | 依赖、命令、测试和检查配置，离线构建使用前两项。本机配置指定项目内虚拟环境 |
| [requirements-local.txt](../requirements-local.txt) | 本地轻量安装清单，包含 SQLite 异步驱动 aiosqlite |
| [uv.lock](../uv.lock) | 当前只有格式版本和 Python 要求，没有依赖包条目。仓库内未见依赖它的构建命令，仍留在原位以兼容外部工具 |
| [pyrightconfig.json](../pyrightconfig.json) | IDE 的源码范围、导入路径、解释器和检查等级。与 pyproject.toml 有部分重复，保留现有配置以避免改变编辑器行为 |
| [alembic.ini](../alembic.ini) | 数据库迁移位置与日志配置。[迁移入口](../packages/db/alembic/env.py)从应用设置获取数据库连接 |
| [Dockerfile.offline](../Dockerfile.offline)、[.dockerignore](../.dockerignore) | [离线打包脚本](../scripts/release/package_offline.ps1)使用的构建文件和 Docker 构建上下文排除规则 |
| [.gitignore](../.gitignore) | Git 忽略规则。根目录若出现 `.DS_Store`，它是 macOS 的目录显示信息，已忽略 |
