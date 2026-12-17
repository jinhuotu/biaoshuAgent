# 多智能体协作

主代理负责分配、运行门禁和最终验收。每张卡只覆盖一个模块和一个写入者。同一工作区内，探索、写入、复核按顺序交接。并行写入需要独立工作区和独立卡片，前后端使用各自仓库的卡。在一个工作区内并行跑独立测试时不要共用临时目录、数据库、报告路径和构建输出。

## 任务卡

将下列 JSON 保存到目标仓库的 `tmp/agents/<任务名>.json` 或仓库外。先替换目标、负责人、契约、文件清单和用例。填写仓库相对路径，用正斜杠，文件名精确到单个文件。不要把口令、原始客户资料或访问令牌写进任务卡、日志或基线。

```json
{
  "project": "backend",
  "goal": "验证协作门禁能识别越界写入",
  "owner": "backend-worker",
  "contract": "无 API 变化。保留已有改动，新增越界文件必须失败。",
  "allow": ["scripts/maintenance/agent_workflow.py", "tests/core/test_agent_workflow.py"],
  "tests": ["tests/core/test_agent_workflow.py"],
  "regression": ["tests/quotes/test_quote_packs.py"]
}
```

前端卡填写 `"project": "frontend"` 和 `"owner": "frontend-worker"`，可省略两个 pytest 数组。涉及接口时在 contract 写明方法、路径、字段、错误和兼容要求。前端门禁串行运行 `npm run build` 和 `npm test`，任一失败都报告 FAIL。修改 src/lib 时按前端 AGENTS.md 补测试。

## 执行顺序

从目标仓库根目录执行。前端调用同级后端虚拟环境和脚本，将下面的 `$backend` 换成 `"..\weitaiAgent"`。

```powershell
$backend = "."
$py = Join-Path $backend ".venv\Scripts\python.exe"
$gate = Join-Path $backend "scripts\maintenance\agent_workflow.py"
$card = "tmp/agents/本轮任务.json"
& $py -B $gate begin $card
```

1. 主代理读取两侧相关规则和工作区状态，确定唯一写入者。先用初始卡执行 `watch`，交给 explorer 只读核对契约、依赖与已有改动，结束后执行 `unchanged`。根据探索结果定稿，用新文件名运行上面的 `begin`。保留同名基线，检查命令退出码，失败即停止交接。
2. 后端 begin 在修改前执行受保护基线、导入和 Ruff 检查，记录 regression 的已知结果。保存允许路径的原始文件或增量供复核。已有工作区变更必须保留，不能通过暂存、提交、刷新保护指纹或改测试断言消除差异。
3. 主代理发给 worker 的信息包含卡片路径、独占范围、契约和验收命令。超出范围时先报告，由主代理复核。完成后串行执行 `& $py -B $gate check $card`。后端 tests 必须全部通过，可含新增测试。regression 中同一用例的新失败、异常原因变化、新跳过或用例消失都会阻断。历史失败逐项报告。保护检查不允许豁免，Ruff 比较同一源行上的问题。仍需按 AGENTS.md 单独报告电缆回归和实际交付物比对结果。
4. 主代理执行 `& $py -B $gate watch $card`。backend-guardian 或 frontend-reviewer 独立复核变更、测试输出、历史差异、接口和样例，给出 PASS 或 FAIL。只读期间暂停写入和构建。主代理执行 `& $py -B $gate unchanged $card` 检查复核期间是否写入。若要复核多次，分别复制卡片为新的文件名调用 watch 和 unchanged，原任务的 check 始终使用原卡。
5. 主代理核实退出码、复核意见及变更文件。失败时退回原写入者处理并重跑 check，禁止直接覆盖旧基线。报告实际变更与原因、定向结果、历史问题、未验证范围、是否需要重启。
6. 主代理在 `unchanged` 通过后，把 worker 和复核报告中的 P2 边界问题追加到 `tmp/agents/findings.md`（级别、触发输入、期望与实际、来源卡片），P1 列入本轮报告的"待确认"清单交用户决定；分级标准见 AGENTS.md 第 16 节。
7. 卡片 PASS 后，主代理更新 [进度台账](progress.md) 中对应业务域那一行（状态、当前任务卡、下一步、待确认数量、更新日期）；FAIL 时状态不变，只在"下一步"写明退回原因。台账只能由主代理修改。

## 跨会话接续

新会话不携带旧对话的上下文，接续前先读 [进度台账](progress.md)，对每张"进行中"的卡片：核对 `.baseline.json` 记录的 HEAD 与当前 HEAD 是否一致、`unchanged` 是否仍通过、allow 路径内已有改动与卡片目标是否相符。一致则从"下一步"继续；工作区已被其他会话改动则暂停交接并向用户报告，不回滚、不覆盖。旧会话仍有子代理运行时不要切换会话，避免两个会话同时写一个工作区。

## 核验边界

- 每次在卡片旁生成独立的 `.baseline.json` 或 `.watch.json`。基线记录仓库、HEAD、Git 索引和工作区内容摘要，覆盖已跟踪、暂存、未跟踪且未被忽略的文件。只读核验连 allow 内的修改也会拒绝。忽略目录中的产物、已撤销的临时写入、文件系统外部副作用和实际写入者身份无法通过前后快照确认。
- 任务卡和快照由主代理保管。该检查用于发现误操作，无法代替操作系统权限。若需要强制只读，使用受限的父会话或只读挂载，并在独立的可写环境执行测试。角色配置的限制见 [Codex 子代理说明](https://developers.openai.com/codex/subagents)。
- 每个 pytest 进程使用独立的临时目录和 STORAGE_ROOT。用例用 tmp_path，不遍历清理仓库共享 tmp。不要并发执行两个写入同一 dist 的前端构建。
- 出现其他会话造成的越界变化时，暂停交接并核实归属，不回滚他人文件。已知失败只限名称及诊断相同的回归项，不能用总数抵消新增失败。
