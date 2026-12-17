"""读取附件正文证据。只在内容明确冲突时拒用，缺少可读文字单独记录。"""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from api.services.document_rules.materials import material_kinds, normalize_material_title
from api.services.tenders.material_identity import material_sources
from api.services.tenders.schema import PlaceholderItem

logger = logging.getLogger("api.services.tenders.match")


class ContentLabels(NamedTuple):
    title: str = ""
    categories: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    status: str = "unreadable"


@lru_cache(maxsize=512)
def _material_content_labels(path: str, modified: int, size: int) -> ContentLabels:
    """路径、纳秒修改时间和大小共同标识文件版本，避免替换后沿用旧结果。"""
    if Path(path).suffix.lower() != ".pdf":
        return ContentLabels(status="no_text_reader")
    try:
        import fitz

        with fitz.open(path) as document:
            text = "\n".join(page.get_text() for page in document)
        title = next((line.strip() for line in text.splitlines() if line.strip()), "")
        # 优先采信标题。正文中的其他资料名称可能只是说明或交叉引用。
        kinds = material_kinds(title) or material_kinds(text)
        return ContentLabels(
            title,
            tuple(sorted(kinds)),
            tuple(sorted(material_sources(title))),
            "read" if title else "no_text",
        )
    except (ImportError, OSError, RuntimeError, ValueError):
        return ContentLabels()


def read_content_labels(path: Path) -> ContentLabels:
    try:
        stat = path.stat()
        return _material_content_labels(str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return ContentLabels()


def content_rejection(expected: set[str], wanted: frozenset[str], labels: ContentLabels) -> str:
    """同时冲突时优先报告资料类别，保持原有返回值和诊断顺序。"""
    if expected and labels.categories and expected.isdisjoint(labels.categories):
        return "content_category_mismatch"
    if wanted and labels.sources and wanted.isdisjoint(labels.sources):
        return "content_source_mismatch"
    return ""


def material_content_check(slot: PlaceholderItem, path: str | Path) -> dict:
    source = Path(path)
    labels = read_content_labels(source)
    expected = material_kinds(slot.title) or material_kinds(slot.hint)
    reason = content_rejection(expected, material_sources(slot.title), labels)
    record = {
        "file": str(source),
        "request": slot.title,
        "normalized": normalize_material_title(slot.title),
        "expected_categories": sorted(expected),
        "content_title": labels.title,
        "content_categories": list(labels.categories),
        "content_sources": list(labels.sources),
        "content_status": labels.status,
        "reason": reason,
    }
    if reason:
        logger.info(
            "MATERIAL_FILE_REJECT %s", json.dumps(record, ensure_ascii=True, sort_keys=True)
        )
    return record
