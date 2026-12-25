# 第三阶段全项目回归与历史核销 · 2026-12-23

**后端全量回归未通过，前端构建及测试通过。** [历史清单](2026-11-13-bidgen-validation.md#L74)的 251 项中，32 项本轮通过，217 项仍失败，2 项已删除。另有 16 项失败未列在原清单中。此次仅核销，未修复业务或调整测试。

[逐项明细 CSV](2026-12-23-phase3-cases.csv) 前 251 行数据按历史行号排列，后附清单外的 16 项失败及 6 项跳过。筛选“结果”为“失败”即可得到当前全部 233 项，按“来源”区分历史与清单外。每行包含完整用例标识、检查点、实际表现和复现命令。位置指向本轮测试中失败或跳过的语句，可能位于测试准备步骤。

| 后端用例范围 | 通过 | 失败 | 跳过 | 本轮执行 |
|---|---:|---:|---:|---:|
| 历史清单仍可定位 | 32 | 217 | 0 | 249 |
| 清单外 | 2,757 | 16 | 6 | 2,779 |
| 合计 | 2,789 | 233 | 6 | 3,028 |

以测试文件名、类或函数名和完整参数匹配，允许目录迁移。249 项唯一命中，未按相似名称合并。提交 `846dbabf` 删除了 `tests/test_toc_numbering_fix.py` 中的 `test_toc_numbering_continuous` 与 `test_missing_item_placement`，尚无等价覆盖证明，均不计为通过。历史清单仅凭标识无法证明失败原因没变，也无法证明清单外失败均为新增回归。通过代表当前断言通过，未逐项追溯修复提交。

## 当前失败分布

| 模块 | 历史仍失败 | 清单外失败 | 合计 | 本轮可观察到的差异 |
|---|---:|---:|---:|---|
| 资料 materials | 63 | 7 | 70 | 资料覆盖缺少 `section_heads` 或 `full`，图片锚点与数量不符。清单外含图片与 PDF 插入 2 项、附件定位 5 项 |
| 生成 generation | 54 | 1 | 55 | 大纲标题带序号，部分资料未找到所属章节，主体核对阻断。清单外标题“投标函（附件一）”缺右括号 |
| 目录 toc | 43 | 0 | 43 | 目录项数量、编号、缩进和占位文本不符，部分场景期望 20 项而得到 9 项 |
| 原表 forms | 23 | 2 | 25 | 原表填值、行高和插图不符。清单外两项在设置测试替身时中断 |
| 技术标 technical | 11 | 3 | 14 | 多个章节未返回有效正文。清单外两项标题文本或格式不符，一项旧对象缺少 `autoDraftBizResp` |
| 商务标 business | 9 | 0 | 9 | 委托代理人署名、商务响应统计和待补提示不符合断言 |
| 流程 workflow | 6 | 0 | 6 | 扫描件提示、身份证标题和占位框合并不符合断言 |
| 布局 layout | 4 | 0 | 4 | 车辆与充电设备位置不符，某边界横坐标约 0.4，要求至少 22 |
| 解析 parsing | 4 | 0 | 4 | 缺少待补充文本，另有模拟数据库方法缺失 |
| 报价 quotes | 0 | 3 | 3 | 报价来源为 estimate，期望 catalog。F3 显示“单价”，期望“不含税单价（元）”。I4 垂直对齐为空，期望居中 |
| 合计 | 217 | 16 | 233 | 按测试目录归类，每个节点只计一次 |

资料、生成、目录共 168 项。多条参数化用例可能由同一原因触发，233 项不能直接换算为独立产品缺陷数。例如，历史第 103、121 行用例的模拟装配只写入 ZIP 文件头，读取时报 `BadZipFile`。第 223 行模拟数据库缺少 `execute`。清单外两条签字溢出用例尝试替换不存在的 `document._page_body_cm`。这些失败需要先核对测试准备与现行契约。

**跳过的 6 项均未验证。** 3 项投标表格缺本地用户样本，1 项原表缺实测标书，另有原表和解析各 1 项缺本地医院验收样本。

## 前两阶段与前端

- 按 `tmp/agents/p1-phase1-results.log` 比对，第一阶段 12 项修复全部通过，另列的既有 21 项仍失败、1 项仍跳过。第二阶段 `tmp/agents/p2-phase2-results.log` 中的 SQLite 和两条 RAR 嵌套解包共 3 项均通过。这些结果已包含在本轮总数中。
- 前端在 `weitaiAgentui` 根目录依次执行 `npm run build` 和 `npm test`。构建成功，55 项测试全部通过，保留 `src/lib/auth.ts` 同时静态与动态导入的构建警告。

## 证据与复现

后端基于 `e7b95713`、前端基于 `1d4b0b76`，两侧均包含当时工作区未提交改动。后端默认收集范围运行 688.71 秒，退出码 1，2 条警告。JUnit 记录 233 项失败、0 项错误，与节点记录一致。自定义 pytest 插件仅记录收集标识和执行结果。

复现在独立 PowerShell 会话、后端根目录执行。全量命令与 CSV 单项命令均使用新的临时目录、存储和 SQLite 库。单项命令可定位断言，依赖执行顺序的现象以全量结果为准。

```powershell
$run = New-Item -ItemType Directory -Path (Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString()))
$env:TEMP = $env:TMP = $env:TMPDIR = $run.FullName
$env:STORAGE_ROOT = Join-Path $run.FullName 'storage'
$env:DATABASE_URL = 'sqlite+aiosqlite:///' + (Join-Path $run.FullName 'isolated.sqlite3').Replace('\','/')
& .venv/Scripts/python.exe -B -m pytest -q --tb=short -p no:cacheprovider --junitxml="$run/backend.xml"
```

原始证据保存在本机后端 `tmp/agents/p3/` 目录，包含 `collected.json`、`results.jsonl`、`backend.xml`、`backend.log`、`exit.json`、`mapping.json` 和 `frontend.log`。前端验收卡为前端仓库的 `tmp/agents/p3ui.json`。
