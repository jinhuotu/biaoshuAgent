"""从大纲与原件准备可检索的历史章节，归档任务和标记共用。"""

from __future__ import annotations

import re
from pathlib import Path

from api.services.tenders.history_source import chapter_ranges
from api.services.tenders.history_text import sanitize_text
from api.services.tenders.schema import BidBrief

TECH_BID_TAG = "tech_bid"
_MIN_CHARS = 40
VOLUME_NAMES = {"business": "商务标", "technical": "技术标"}
_DROP_MARKS = (
    "目录",
    "目次",
    "封面",
    "报价表",
    "报价清单",
    "投标报价",
    "已标价",
    "工程量清单",
    "开标一览",
    "类似业绩",
    "类似项目",
)


def drop_title(title: str) -> bool:
    n = re.sub(r"\s+", "", title or "")
    n = re.sub(r"^[一二三四五六七八九十]+、", "", n)
    n = re.sub(r"^第[一二三四五六七八九十百零〇两\d]+章", "", n)
    return any(mark in n for mark in _DROP_MARKS)


def chapters_from_outline(items) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    title = ""
    parts: list[str] = []

    def flush() -> None:
        nonlocal title, parts
        if title or parts:
            body = "\n".join(p for p in parts if p.strip())
            out.append((title, body))
        title = ""
        parts = []

    for item in items or []:
        if getattr(item, "skipped", False):
            continue
        level = int(getattr(item, "level", 1) or 1)
        head = (getattr(item, "rawTitle", "") or getattr(item, "title", "") or "").strip()
        body = (getattr(item, "draftBody", "") or "").strip() or (
            getattr(item, "body", "") or ""
        ).strip()
        if level <= 1:
            flush()
            title = head
            if body:
                parts.append(body)
        else:
            if not title:
                title = head
            elif head:
                parts.append(head)
            if body:
                parts.append(body)
    flush()
    return out


def chapters_from_docx(path: Path) -> list[tuple[str, str]]:
    from docx import Document
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(str(path))
    chunks: list[tuple[str, list[str]]] = [("封面", [])]
    starts = {start: title for title, start, _end in chapter_ranges(doc)}
    for index, child in enumerate(doc.element.body.iterchildren()):
        if child.tag == qn("w:p"):
            para = Paragraph(child, doc)
            text = (para.text or "").strip()
            if not text:
                continue
            if index in starts:
                chunks.append((text, []))
                continue
            chunks[-1][1].append(text)
        elif child.tag == qn("w:tbl"):
            table = Table(child, doc)
            lines: list[str] = []
            for row in table.rows:
                cells = []
                seen: set[str] = set()
                for cell in row.cells:
                    t = (cell.text or "").strip()
                    if t and t not in seen:
                        seen.add(t)
                        cells.append(t)
                if cells:
                    lines.append(" ".join(cells))
            if lines:
                chunks[-1][1].append("\n".join(lines))
    out: list[tuple[str, str]] = []
    for title, lines in chunks:
        body = "\n".join(lines).strip()
        if title or body:
            out.append((title, body))
    return out


def resolve_chapters(items, docx_path: Path | None) -> list[tuple[str, str]]:
    outlined = chapters_from_outline(items)
    docx_ch = chapters_from_docx(docx_path) if docx_path is not None and docx_path.is_file() else []
    if not outlined:
        return docx_ch
    return _fill_from_docx(outlined, docx_ch)


def prepare_chapters(
    chapters: list[tuple[str, str]],
    *,
    record_id: int,
    volume: str,
    brief: BidBrief | None = None,
    outcome: str = "",
) -> list[dict]:
    vol = volume if volume in VOLUME_NAMES else "business"
    label = VOLUME_NAMES[vol]
    ready: list[dict] = []
    for title, body in chapters:
        if drop_title(title):
            continue
        clean_title = sanitize_text(title, brief).strip() or "章节"
        clean_body = sanitize_text(body, brief)
        if len(re.sub(r"\s+", "", clean_body)) < _MIN_CHARS:
            continue
        tags = [TECH_BID_TAG, clean_title[:40], f"volume:{vol}"]
        if record_id:
            tags.append(f"record:{int(record_id)}")
        if outcome in {"won", "lost"}:
            tags.append(f"outcome:{outcome}")
        ready.append(
            {
                "title": clean_title[:40],
                "body": clean_body,
                "name": f"{label}·{clean_title}"[:255],
                "tags": tags,
                "volume": vol,
            }
        )
    return ready


def _fill_from_docx(
    outlined: list[tuple[str, str]], docx_ch: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for title, body in outlined:
        if len(re.sub(r"\s+", "", body)) >= _MIN_CHARS:
            out.append((title, body))
            continue
        got = _find_docx(title, docx_ch)
        out.append((title, got or body))
    return out


def _find_docx(title: str, chapters: list[tuple[str, str]]) -> str:
    key = _compact(title)
    if len(key) < 2:
        return ""
    for other, body in chapters:
        name = _compact(other)
        if not name:
            continue
        if key in name or name in key:
            return body
    return ""


def _compact(title: str) -> str:
    n = re.sub(r"\s+", "", title or "")
    n = re.sub(r"^[一二三四五六七八九十]+、", "", n)
    n = re.sub(r"^第[一二三四五六七八九十百零〇两\d]+章", "", n)
    n = re.sub(r"^[（(][一二三四五六七八九十\d]+[)）]", "", n)
    return n
