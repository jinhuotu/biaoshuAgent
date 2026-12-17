"""只解析源码，不启动应用。统计后端静态依赖，包含局部导入与类型检查分支。"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
type Graph = dict[str, set[str]]


def modules(root: Path) -> dict[str, Path]:
    """与后端启动时的包搜索路径一致，排除测试和数据库迁移。"""
    result = {}
    for folder, base in (("apps/api", "apps"), ("packages", "packages"), ("workers", ".")):
        for path in (root / folder).rglob("*.py"):
            relative = path.relative_to(root / base)
            if {"tests", "versions", "__pycache__"}.intersection(relative.parts):
                continue
            if path.name == "conftest.py" or path.name.startswith("test_"):
                continue
            name = ".".join(relative.with_suffix("").parts).removesuffix(".__init__")
            result[name] = path
    return result


def imports(path: Path, name: str, files: dict[str, Path]) -> Iterator[str]:
    package = name if path.stem == "__init__" else name.rpartition(".")[0]
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                # from pkg import mod 指向子模块，from pkg.mod import func 指向定义模块。
                candidate = f"{base}.{alias.name}"
                yield candidate if candidate in files else base


def scan(root: Path = ROOT) -> Graph:
    files = modules(root)
    return {
        name: {dep for dep in imports(path, name, files) if dep in files and dep != name}
        for name, path in files.items()
    }


def cycles(graph: Graph) -> list[list[str]]:
    """用 Kosaraju 算法找出能互相到达的模块组，每组只报告一次。"""
    reverse: Graph = {name: set() for name in graph}
    for source, targets in graph.items():
        for target in targets:
            reverse[target].add(source)

    seen: set[str] = set()

    def visit(edges: Graph, name: str, order: list[str]) -> None:
        if name in seen:
            return
        seen.add(name)
        for target in sorted(edges[name]):
            visit(edges, target, order)
        order.append(name)

    finished: list[str] = []
    for name in sorted(graph):
        visit(graph, name, finished)
    seen.clear()
    groups = []
    for name in reversed(finished):
        if name not in seen:
            group: list[str] = []
            visit(reverse, name, group)
            if len(group) > 1:
                groups.append(sorted(group))
    return sorted(groups, key=lambda group: (-len(group), group))


def upward_imports(graph: Graph) -> list[tuple[str, str]]:
    """列出公共包回调 API 层、服务回调 HTTP 入口或依赖注入的情况。"""
    http_modules = {
        "api.app",
        "api.authentication",
        "api.deps",
        "api.diagnostics",
        "api.middleware",
        "api.routers",
    }
    return sorted(
        (source, target)
        for source, targets in graph.items()
        for target in targets
        if (source.startswith(("db.", "common.")) and target.startswith("api."))
        or (
            source.startswith("api.services.")
            and (target in http_modules or target.startswith(("api.routers.", "api.middleware.")))
        )
    )


if __name__ == "__main__":
    graph = scan()
    print(f"后端模块 {len(graph)} 个，静态依赖 {sum(map(len, graph.values()))} 条")
    for source, target in upward_imports(graph):
        print(f"反向依赖  {source} -> {target}")
    for group in cycles(graph):
        print(f"循环依赖组 ({len(group)})  {', '.join(group)}")
