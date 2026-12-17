# 后端脚本

以下路径从后端仓库根目录运行。Python 命令使用项目虚拟环境。自动化测试放在 [tests](../tests/README.md)，这里保留需要手动调用、有环境依赖或供服务启动的入口。

| 用途 | 入口 | 运行前须知 |
|---|---|---|
| 保护基线 | `python scripts/protected_baseline.py --check` | 只读核对受保护文件。省略 --check 会写入基线 |
| 本地演示库 | `python scripts/seed/init_local_db.py` | 创建本地 SQLite 表并写入管理员，生产库使用 Alembic |
| 账号和角色 | `python scripts/seed/seed_admin.py` | 写入配置指向的数据库 |
| 示例智能体 | `python scripts/seed/seed_agents.py` | 需要先完成数据库迁移 |
| MCP 注册 | `python scripts/seed/seed_mcp_utility.py` | 注册下方工具服务 |
| MCP 运行时 | `python scripts/mcp_utility_server.py` | 平台按固定相对路径启动，使用 stdio |
| 布局工作流 | `python scripts/seed/seed_layout_workflow_v2.py` | 使用 [案例模板](kb_cases/)，发布 v2 并下线旧版。旧版 seed_layout_workflow.py 仅转发 |
| Word 资料导入 | `python scripts/maintenance/import_tender_word_library.py --help` | 默认预览，--commit 会写入 |
| 资料合并 | [consolidate_tender_library.py 操作说明](maintenance/consolidate_tender_library.md) | 默认只读，执行合并前核对计划和备份 |
| Word 手动回归 | `python scripts/regression/regress_word_library.py --help` | 依赖已有标书快照，生成回归报告 |
| 离线镜像 | `./scripts/release/package_offline.ps1` | 需要 Docker，默认输出到 release/ |

新增脚本按用途说明输入、输出和写入范围。一次性源码补丁不作为维护入口保留。临时产物放到仓库根目录的 tmp/ 下，避免与其他任务共用子目录。
