# 后端测试

在后端项目根目录运行。以下命令使用项目虚拟环境中的 Python。

```powershell
python -m pytest --collect-only -q
python -m pytest -q
python -m pytest tests/quotes -q
python -m pytest tests/tenders/technical tests/tenders/toc -q
python -m pytest tests/bidgen/test_bidgen_fusion.py tests/bidgen/test_bidgen_history.py -q
python scripts/protected_baseline.py --check
```

默认收集范围由 [pyproject.toml](../pyproject.toml) 配置，包含 `tests/` 和压缩包标书包内回归。只指定 `tests/` 会漏掉压缩包服务包内的回归。标准版抽离与生成的日常验收不依赖电缆基准数据。

| 目录 | 测试内容 |
|---|---|
| [bidgen](bidgen/) | 统一标书生成、解析、融合与快照 |
| [bid_table](bid_table/) | 投标表格导入与校验 |
| [tenders](tenders/) | 通用标书，详细分类见下表 |
| [quotes](quotes/) | 报价导入、核算、规则包和输出 |
| [knowledge](knowledge/) | 知识库、媒体解析、有效期和检索 |
| [chat](chat/) | 对话、图像和知识路由 |
| [layout](layout/) | 布局、CAD 与案例回归 |
| [documents](documents/) | 文档转换 |
| [core](core/) | 接口基础、审批、菜单、工作流、日志及数据库兼容 |
| [tender_package](../apps/api/services/tender_package/) | 包内回归，保持原位 |

电缆专项及其自测已移除。默认收集仍包含[共享工具兼容测试](tenders/test_shared_tools.py)和[接口下线测试](core/test_cable_retirement.py)，保留原表、分页、资料、图片质量和评分来源等标准版回归。

## 通用标书

| tests/tenders 下的子目录 | 归属 |
|---|---|
| parsing/ | 输入、解包、需求解析和比对 |
| business/、technical/ | 商务和技术专项规则 |
| forms/、toc/ | 格式、表单、标题和目录 |
| materials/、company_library/ | 资料匹配、证据、公司信息与资料库 |
| generation/、workflow/ | 组卷、工作台、记录与归档 |
| integrations/ | 外部渲染、预览和连接异常 |

## 新增与查找

- 测试以 test_ 开头，文件名在各目录间保持唯一。历史记录中的旧路径可以按原文件名查找，或运行 `python -m pytest -k test_tender_assemble -q`。
- 公共样本放在 [fixtures](fixtures/)，标书专用样本放在 [tenders/fixtures](tenders/fixtures/)。样本应有独立依据。测试运行产生的文件优先使用 tmp_path，避免写入仓库或样本目录。
- 一些验收用例依赖本地原件或 RAR 工具。可用 `-rs` 查看跳过原因。测试期望值必须有独立依据。
- 手动初始化、迁移和发布见[脚本说明](../scripts/README.md)。运行时请使用新路径，旧版布局工作流仍保留兼容入口。
