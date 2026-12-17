"""历史记录、原文选择及 Word 章节边界。原文目录不受入库筛选影响。"""

from __future__ import annotations

import re
from pathlib import Path

from docx import Document

from api.services.tenders.schema import BidBrief
from api.services.tenders.volume_rules import slot_volume
from db.models.tender import TenderRecord

_H1_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百零〇两\d]{1,4}章|[一二三四五六七八九十]{1,3}、)\S"
)


def archive_state(row: TenderRecord) -> dict:
    raw = (row.brief_json or {}).get("_historyArchive", {})
    return raw if isinstance(raw, dict) else {}


def files_of(row: TenderRecord, volumes: list[str] | None) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if volumes is None or "business" in volumes:
        name = (row.docx_file or "").strip()
        if name:
            pairs.append(("business", name))
    if volumes is None or "technical" in volumes:
        name = (getattr(row, "tech_docx_file", None) or "").strip()
        if name:
            pairs.append(("technical", name))
    return pairs


def file_name(row: TenderRecord, volume: str) -> str:
    if volume == "technical":
        return (getattr(row, "tech_docx_file", None) or "").strip()
    return (row.docx_file or "").strip()


def brief_of(row: TenderRecord) -> BidBrief:
    raw = row.brief_json if isinstance(row.brief_json, dict) else {}
    try:
        return BidBrief.model_validate(raw)
    except Exception:
        # 兼容旧记录的异常字段，仍允许从原文件读取章节。
        return BidBrief()


def _heading_level(para, *, style_only: bool = False) -> int | None:
    from docx.oxml.ns import qn

    style = para.style
    name = (style.name or "").replace(" ", "").lower() if style else ""
    if "toc" in name or "目录" in name or "PAGEREF" in para._p.xml:
        return None
    if not style_only:
        ppr = para._p.find(qn("w:pPr"))
        lvl = ppr.find(qn("w:outlineLvl")) if ppr is not None else None
        if lvl is not None:
            raw = lvl.get(qn("w:val"), "")
            return int(raw) if raw.isdigit() and int(raw) < 9 else None
    seen = set()
    while style is not None and style.style_id not in seen:
        seen.add(style.style_id)
        match = re.fullmatch(
            r"(?:heading|标题)([1-9])",
            (style.name or "").replace(" ", "").lower(),
        )
        if match:
            return int(match[1]) - 1
        ppr = style.element.find(qn("w:pPr"))
        lvl = ppr.find(qn("w:outlineLvl")) if ppr is not None else None
        raw = lvl.get(qn("w:val"), "") if lvl is not None else ""
        if raw.isdigit() and int(raw) < 9:
            return int(raw)
        style = style.base_style
    return None


def _is_h1(para, top_level: int = 0, *, legacy_style: bool = False) -> bool:
    name = (para.style.name or "").lower() if para.style else ""
    if "toc" in name or "目录" in name or "PAGEREF" in para._p.xml:
        return False
    text = (para.text or "").strip()
    level = _heading_level(para, style_only=legacy_style)
    if level is not None:
        return level == top_level
    return bool(_H1_RE.match(text)) and len(text) <= 80


def chapter_ranges(doc) -> list[tuple[str, int, int]]:
    """共享的原文切章边界；目录/封面不参与最高层级推断。"""
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    from api.services.tenders.format_index import toc_block_ids

    kids = list(doc.element.body)
    toc = set(toc_block_ids(doc))
    toc_end = max((i for i, el in enumerate(kids) if el in toc), default=-1)
    paras = [
        (i, Paragraph(el, doc)) for i, el in enumerate(kids) if el.tag == qn("w:p") and i > toc_end
    ]
    paras = [
        (i, p)
        for i, p in paras
        if re.sub(r"\s+", "", p.text)
        not in {
            "投标文件",
            "商务标",
            "技术标",
            "商务标投标文件",
            "技术标投标文件",
        }
    ]
    # 旧模板的标题样式可能从 Heading 5 起步；同样式的漏标标题也要识别。
    style_levels = [_heading_level(p, style_only=True) for _, p in paras if p.text.strip()]
    style_levels = [n for n in style_levels if n is not None]
    top_paras = [
        p
        for _, p in paras
        if p.text.strip()
        and style_levels
        and _heading_level(p, style_only=True) == min(style_levels)
    ]
    legacy = bool(
        style_levels
        and min(style_levels) > 0
        and (
            not any(_heading_level(p) == 0 for p in top_paras)
            or any(
                p._p.find("./" + qn("w:pPr") + "/" + qn("w:outlineLvl")) is None for p in top_paras
            )
        )
    )
    top = min(style_levels) if legacy else 0
    heads = [
        (p.text.strip(), i)
        for i, p in paras
        if p.text.strip() and _is_h1(p, top, legacy_style=legacy)
    ]
    return [
        (title, start, heads[n + 1][1] if n + 1 < len(heads) else len(kids))
        for n, (title, start) in enumerate(heads)
    ]


def source_files(row) -> list[tuple[str, Path]]:
    from api.services.tenders.assets import tenders_output_dir

    root = tenders_output_dir()
    source = (row.brief_json or {}).get("_historySource")
    pairs = [("", source)] if source else files_of(row, None)
    return [
        (vol, root / name)
        for vol, name in pairs
        if name and Path(name).name == name and (root / name).is_file()
    ]


def source_chapters(row) -> list[dict]:
    out = []
    for volume, path in source_files(row):
        for title, start, _end in chapter_ranges(Document(str(path))):
            out.append(
                {
                    "volume": volume or slot_volume("", title),
                    "title": title[:40],
                    "displayTitle": title,
                    "docId": "",
                    "previewKey": str(start),
                }
            )
    return out
