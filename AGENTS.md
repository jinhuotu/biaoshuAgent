# AGENTS.md · 统一标书生成引擎

本文件是本仓库的最高优先级开发规则。后续所有对话、代理和开发者在修改本仓库前必须先读取并遵守本文件。

本文件约束所有在本仓库工作的 AI 代理与开发者。**与其它需求冲突时，本文件优先。**

## 1. 产品目标与任务边界

当前开发范围是标准版商务标和技术标的抽离与生成。保留普通文件、单层和嵌套压缩包、分包输入的兼容性。

主流程包括上传、解析分类、抽离招标原表与评分要求、匹配资料、填报、生成装配和交付验证。产出止于端口文件、填报数据和交付清单，不做平台自动上传。

电缆专项实现和接口已下线。标准版任务无需准备电缆基准数据。共享工具仍按实际影响范围测试，任何实际运行的失败都应如实记录。

## 2. 总体架构原则

- 将单层文件输入扩展为可递归的文档包输入。
- 压缩包、目录、文件和嵌套压缩包必须形成统一 `PackageTree`。
- 分包、父级压缩包、原始路径、产品范围和资料范围必须作为 `DocumentContext` 传递给现有生成逻辑。
- 输出必须依据 `DeliveryManifest` 回装原始目录和压缩包层级。
- 行业差异通过 profile、规则和配置扩展，不复制整套生成流程。
- 普通标书、单层压缩包和嵌套压缩包默认向后兼容。

## 3. 输入能力与阻断规则

- 生成前必须执行输入预检。
- 当前支持 Word 格式投标邀请书；PDF 投标邀请书当前不可自动解析。
- 关键文件格式不受支持时，必须在生成前阻断，不得静默跳过、猜测填充或标记为成功。
- 阻断信息必须包含文件路径、原因和建议处理方式。
- 非关键的不支持文件可以进入 `warning`，但必须保留原件。
- 统一状态为 `ready`、`warning`、`blocked`。

## 4. 兼容性与变更原则

- 未有独立回归证据前，不得改变现有普通技术标和商务标的输出行为。
- 新增嵌套压缩包能力必须扩展现有流程，不得破坏单层输入。
- 每轮只改一个明确模块；不得同时重构商务标、技术标、模板和资料库。
- 修改前记录基线结果，修改后比较状态、文件数量、路径、内容、分包关系和资料来源。
- 跨对话工作必须先检查工作区已有变更，不得覆盖其他对话的修改。

## 5. 受保护模块（禁止修改）

| 路径 | 说明 |
|---|---|
| `apps/api/services/tender_package/**` | 压缩包标书既有实现（解包/分类/SSOT/货物适配/向导） |
| `apps/api/routers/tenders.py` | 通用版路由 |
| `E:/code/python/weitaiAgentui/src/views/TendersView.vue` | 通用版前端（外部仓库） |

tenders/** 现已开放，修改时仍须在交付说明中列出变更文件与理由；
tender_package/**、routers/tenders.py、TendersView.vue 保持保护，需要改动时由用户逐次授权。

任何一次改动前后都必须通过：

```powershell
E:\code\python\weitaiAgent\.venv\Scripts\python.exe scripts\protected_baseline.py --check
```

有差异即视为违规。上述任务例外由用户明确授权，修改后必须复核基线并在交付说明中列出变更文件与理由。

## 6. 新代码位置

标准版在 `apps/api/services/bidgen/` 和 `apps/api/services/tenders/` 的现有职责内扩展，测试放在 `tests/bidgen/` 或 `tests/tenders/` 对应领域。分页、原表核对、资料绑定、Word 资料装配、图片质量和评分来源由 `apps/api/services/tender_shared/` 提供，继续纳入标准版验收。`cablepkg` 中对应的六个旧路径仅用于兼容历史导入。

电缆专项适配器已移除。第 7–10 节的导入边界、历史适配器白名单、证据红线和只读保护继续有效。静态导入检查每轮都执行，无需读取电缆数据。

## 7. import 规则

- `cablepkg/**` 内**禁止** import `api.services.tenders.*` 与 `api.services.tender_package.*`
- **唯一例外**：`cablepkg/adapters.py`
- 违规判定用静态检查，不靠人工看：

```powershell
E:\code\python\weitaiAgent\.venv\Scripts\python.exe -c "import ast,pathlib,sys; bad=[(str(p),n.module) for p in pathlib.Path('apps/api/services/cablepkg').rglob('*.py') if p.name!='adapters.py' for n in ast.walk(ast.parse(p.read_text(encoding='utf-8'))) if isinstance(n,ast.ImportFrom) and n.module and ('services.tenders' in n.module or 'services.tender_package' in n.module)]; print(bad); sys.exit(1 if bad else 0)"
```

## 8. 适配器白名单（只读）

`adapters.py` 只允许包装以下入口，且必须以**只读**方式调用：

| 模块 | 允许入口 | 签名 |
|---|---|---|
| `tender_package.unpack` | `unpack` | `unpack(source, destination, *, limits=Limits(), password=None)` |
| `tender_package.formats` | `unpack_extended` | `unpack_extended(source, destination, *, limits=Limits(), password=None)` |
| `tender_package.classify` | `classify` | `classify(manifest, root, *, overrides=None, content_reader=read_content)` |
| `tender_package.ssot` | `build_ssot` / `read_ssot` / `digest` | `build_ssot(manifest, root, module2_source, *, rules=None)`、`read_ssot(source)`、`digest(value)` |

**白名单之外一律禁止**，包括但不限于：`web.py`、`wizard.py`、`goods_adapter.py`、`review.*`、`completion.py`、`closure.py`、`tenders.*` 的任何函数。

任务状态从 `storage/` 下的 JSON 直接读取，不通过 `web.PackageStore`。

三条契约（缺一即视为不合规）：

1. **不改行为**：适配器不得给被调用方传入会改变其持久化或全局状态的参数；解包不得写入原始输入目录。
2. **可关闭**：`adapters.ENABLED = False` 时，`cablepkg` 必须在缺省数据集上仍能跑通单元测试（证明不依赖旧模块也可运行）。
3. **可对拍**：同一输入连续调用两次，输出字节一致；调用前后 `protected_baseline.py --check` 必须通过。

## 9. 证据等级红线

| 级别 | 含义 | 可标记可投标 |
|---|---|---|
| L0 | 真实检测报告（有报告编号、页码） | 是 |
| L1 | 企业型式试验 / 产品主数据 | 是 |
| L2 | 标准限值 / 需求照录 | 否 |
| L3 | 结构设计计算 | 否 |
| L4 | 示例占位 | 否 |

- L2–L4 的行**不得**使任务进入可投标状态
- 保证值列**禁止**出现「响应」「完全响应」「满足」「满足要求」等空洞表述
- **禁止**生成或修改检测报告本体；只允许生成结构骨架，且不得包含机构名称、CMA/CNAS 编号、报告编号、签章
- 关键参数（参数名称带 `※`）在 L2 及以下时必须阻断

## 10. 数据来源

| 文件 | 用途 | 可写？ |
|---|---|---|
| `storage/cable-seed/parameters.json` | 769 行参数基准数据（L2/L3/L4） | **只读** |
| `storage/cable-seed/detection_matrix.xlsx` | 检测项目对照 | 只读 |
| `storage/cable-seed/report_skeleton.docx` | 报告骨架模板 | 只读 |

需要新数据时新建文件，不覆盖 seed。

## 11. 工作方式

主代理接到自然语言需求时，主动读取 [项目开发技能](.agents/skills/weitai-development/SKILL.md) 并决定分工，用户无需指定流程或准备提示词。只读请求保持只读，明确的低风险单模块修改由主代理直接处理，保留本文件的全部适用检查。子代理只执行分配的职责，不再调度。

每次启动子智能体前，主代理都要先在对话中向用户说明中文角色名、与界面对应的任务名和本次具体职责。并行启动时逐个列明，重试、替补和独立复核也要提示。例如「即将启动代码分析师（Fix4 scan），负责只读排查 4 项测试失败的原因。」

协作任务由主代理独占正式验收。每卡只读探索最多 1 轮，首次验收后仅凭新证据追加最多 2 次重验，独立复核最多 2 轮。相同失败连续 2 次无进展或剩余次数不足时，停止自动处理，保留现场和待验收记录，报告阻塞。跨会话、重派和替补沿用原卡计数，不得换卡重置。只有本卡 P0 可以在授权范围内修复，卡外问题不扩展处理。按[协作流程](docs/agent-workflow.md)核实完整证据，独立通过并完成必要记录后立即停止，不再查找其他问题。

跨仓、跨模块、契约、权限、持久化、标书生成与交付等复杂或高风险改动，以及用户明确要求协作时，主代理须主动调用子代理，按 [协作流程与任务卡](docs/agent-workflow.md) 执行。主代理负责基线、文件归属和最终验收，依次安排 explorer、backend-worker、backend-guardian。每张任务卡仅一个写入者，探索和复核前后核验只读范围。不得用已有失败抵消新增问题。

进度台账在 [docs/progress.md](docs/progress.md)。任何新会话开始前先读台账，核对进行中任务卡的基线与当前工作区，再决定接续哪一步。每张卡 PASS 后由主代理更新台账；worker 和复核代理不得修改台账。

1. 一轮只做一个模块，模块自带测试；不要一次铺开多个模块
2. 提交前必须：定向 pytest 通过 + 基线检查通过 + import 静态检查通过
3. 不要重构受保护模块，即使认为它重复或可简化
4. 不要"顺手"修改无关文件
5. **测试金标准必须独立于被测实现**：不得用同一段逻辑生成期望值。`storage/cable-seed/` 只能作为回归基线，不能作为正确性证明；新增判定规则时，必须另附人工标注或来自招标原表的独立用例，且断言到字段级（算子、数值、条件、限定词），不能只比算子。

## 12. 验证命令

按任务选择定向用例和相关回归。以下以标准版原表抽离与生成为例，仍须执行第 11 节适用的全部检查。

```powershell
$py = "E:\code\python\weitaiAgent\.venv\Scripts\python.exe"
& $py -m pytest tests/bidgen/test_bidgen_fusion.py tests/bidgen/test_bidgen_history.py -q
& $py -B -c "from scripts.maintenance.agent_workflow import ensure_imports; ensure_imports()"
& $py scripts\protected_baseline.py --check
```

默认测试范围见 [测试说明](tests/README.md)。验证接口下线与历史导入兼容时执行 `& $py -m pytest tests/core/test_cable_retirement.py tests/tenders/test_shared_tools.py -q`。不得跳过任务卡指定的测试。

## 13. 接口与数据约定（原 `.cursor/rules/core.mdc`、`python-fastapi.mdc`）

- 接口统一 `{ code, msg, data }`，成功 `code === 0`。成功用 `common.response.ok`，业务失败抛 `AppError(ErrorCode, ...)`，由全局处理器转 JSON；禁止自造响应壳。
- JSON 字段沿用现有 **camelCase**（如 `baseId`、`createdAt`）；用户可见 `msg` 用中文。未要求时不要改路径、方法、字段名。
- 路由保持薄，逻辑放 `apps/api/services/`，Pydantic 放 `apps/api/schemas/`。新路由用 `APIRouter(prefix=..., tags=[...])`，在 `api.app.create_app` 以 `settings.api_prefix`（`/api/v1`）挂载。
- 鉴权依赖用 `api.deps` 的 `CurrentUser` / `AdminUser` / `SuperuserUser` / `DbSession`。上传接口不要用 HTTPBearer，避免 Form 被判未登录。
- SQLAlchemy 2.0 async + `selectinload`；模型列写中文 `comment`。表结构变更必须加 Alembic 迁移。请求路径不要写 `chat_messages`（对话热路径走 Redis）。
- LLM 运行时不读 `.env` 的 `LLM_*`，走模型管理；知识库入库/RAG 需要已启用的 Embedding。
- 导入用 `api` / `common` / `db` / `workers`（Poetry `packages.from`）；IDE 标红不等于写错。
- 禁止从 zhongji 迁入窑炉 / 铸造 / SCADA / 数据治理等行业业务。禁止提交 `.env`、密钥、OCR/LLM Key。
- 改 API 后提醒用户重启服务（无 `--reload`），否则新路由会 404。

```python
# ❌ 自造响应
return {"success": True, "result": item}

# ✅
from common.response import ok
from common.errors import AppError, ErrorCode
return ok(item.model_dump())
raise AppError(ErrorCode.NOT_FOUND, "知识库不存在", status_code=404)
```

## 14. 测试约定

- 测试放 `tests/`，优先不连真实 MySQL/Qdrant；异步测试加 `@pytest.mark.asyncio`。
- 新增逻辑必须有对应测试，定向命令形如 `& $py -m pytest tests/<domain> -q`。

## 15. 代码风格（原 `.cursor/rules/code-style.mdc`）

正确性优先：分支、边界、错误码、接口契约必须对。下面只约束“长相”，不得借机删校验或写错逻辑。

- 先改现有函数/文件；新逻辑能放进相邻模块就不要新建一大坨。单次补丁宁短不长。
- 对外字段、schema、URL 跟现有契约；局部变量允许 `n`、`ok`、`rows`、`item` 这类短名，不要满屏 `handleXxx` / `processXxxData`。
- 注释能不写就不写：禁止函数头八股、逐步讲解、复述代码。只有不明显的坑（时区、权限、兼容旧字段）才在旁边写半句；不要每个 `def` 都写 docstring。
- 允许少量重复、临时变量、早 return；不要为了“优雅”硬抽一层，也不要为对齐把参数排成表格或整文件重新格式化。
- 不要无脑 try/except：只包真会失败且能处理的地方，预料中的业务错误继续抛 `AppError`。禁止 `except Exception: pass`、捕获后只 log 再空过。
- 排查痕迹最多留一两处注释掉的 `print` / `logger.debug`，不要打印 token、密码、密钥。

```python
# ❌ 模板腔
async def handle_document_review_process(document_id: str) -> None:
    """处理文档审核流程。"""
    try:
        return await perform_review_operation(document_id)
    except Exception:
        pass

# ✅
async def review_doc(db, doc_id: str, action: str) -> None:
    doc = await load_doc(db, doc_id)
    if doc is None:
        raise AppError(ErrorCode.NOT_FOUND, "文档不存在", status_code=404)
    # 已通过的不能再拒，避免检索里来回晃
    if doc.review_status == "approved" and action == "reject":
        raise AppError(ErrorCode.CONFLICT, "已通过文档不可驳回", status_code=409)
    await apply_review(db, doc, action)
```

回复要求：面向用户时一两句说清改了什么（以及是否需要重启 API），不复述代码。子代理向编排者汇报时，按其角色定义中的报告格式输出改动文件与验收结果，以便门禁代理核对。

## 16. 问题处理与修复授权

发现问题和修改代码是两件事。任何代理在执行任务卡时发现卡外问题，一律只记录，不修改。

| 级别 | 判定 | 处理 |
|---|---|---|
| P0 | 验收命令失败、接口契约不符、触碰受保护路径、可能丢数据或写错库 | 当前卡内必须修 |
| P1 | 卡内路径、有可复现输入、行为与契约不符 | 写入报告"待确认"清单，用户确认后另开一张卡 |
| P2 | 需特殊输入 / 并发 / 时序 / 空值才触发，且不在契约范围内 | 追加到 `tmp/agents/findings.md`，不修，不影响 PASS |
| P3 | 改进建议、可能的边界问题 | 不记录，不提 |

修复类任务卡必须遵守：

1. 一卡一问题；先写出能复现该问题的失败测试，再改代码。写不出失败测试的不算缺陷。
2. 验收 = 该测试由红转绿，且原有定向测试不回归。
3. 修复不得顺带重构，不得改动与该问题无关的文件。
4. 不做"预防性"修改：没有失败测试证明需要的校验、兜底、兼容分支，不要加。
5. 报告中的每个问题必须附：触发输入、期望 vs 实际、复现命令；三者缺一直接按 P3 处理。

没有任务卡的普通对话同样适用：只回答用户提出的问题，不主动列出用户未问到的问题、边界情况或改进建议。用户明确要求审查时，审查结果按上表分级输出，只报告，不修改代码；修改需用户确认后另开任务卡。
